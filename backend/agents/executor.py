"""Executor Agent — orchestrates the full pipeline: scan → analyze → risk → trade."""

import asyncio
import logging
import traceback
from datetime import datetime
from typing import Optional

from backend.agents.analyst import AnalystAgent
from backend.agents.risk_manager import RiskManager
from backend.agents.scanner import ScannerAgent
from backend.config import TradingMode, settings
from backend.db.database import SignalRow, TradeRow, async_session
from backend.models.trade import TradeSignal
from backend.services.paper_trading import PaperTradingEngine
from backend.services.polymarket_client import PolymarketClient
from backend.strategies.scalper import ScalpManager

logger = logging.getLogger(__name__)


class ExecutorAgent:
    """Orchestrates the full trading pipeline.

    Pipeline: Scanner → Analyst → Risk Manager → Executor
    Supports paper and live trading modes.
    """

    def __init__(
        self,
        client: PolymarketClient,
        paper_engine: PaperTradingEngine,
        scanner: ScannerAgent,
        analyst: AnalystAgent,
        risk_manager: RiskManager,
    ):
        self.client = client
        self.paper_engine = paper_engine
        self.scanner = scanner
        self.analyst = analyst
        self.risk_manager = risk_manager
        self._running = False
        self.scalp_manager = ScalpManager()
        self._activity_log: list[dict] = []
        self._error_log: list[dict] = []
        self._max_log_size = 500
        self._max_error_log_size = 100
        self._callbacks: list = []
        self._consecutive_failures = 0

    def on_activity(self, callback):
        """Register callback for activity log events."""
        self._callbacks.append(callback)

    @property
    def activity_log(self) -> list[dict]:
        return self._activity_log.copy()

    @property
    def error_log(self) -> list[dict]:
        return self._error_log.copy()

    @property
    def is_running(self) -> bool:
        return self._running

    async def run_pipeline_once(self) -> list[dict]:
        """Execute one full pipeline cycle."""
        cycle_results = []

        # Step 1: Scan
        self._log("scanner", f"Scanning markets...")
        market_signals = await self.scanner.scan_once()
        self._log(
            "scanner",
            f"{len(market_signals)} signals from "
            f"{self.scanner.scan_count} scans"
        )

        if not market_signals:
            return cycle_results

        # Pre-check: skip analysis entirely if already at max exposure (saves LLM API calls)
        current_prices = {ms.market_id: ms.current_price_yes for ms in market_signals}
        portfolio_value = self.paper_engine.get_total_value(current_prices)
        positions_value = self.paper_engine.get_positions_value(current_prices)
        current_exposure = positions_value / portfolio_value if portfolio_value > 0 else 0
        if current_exposure >= settings.max_exposure_pct:
            self._log(
                "risk",
                f"Skipping analysis — at max exposure ({current_exposure:.1%})",
            )
            # Still run scalp/SL/TP checks below
            trade_signals = []
        else:
            # Step 2: Analyze
            self._log("analyst", f"Analyzing {len(market_signals)} market signals...")
            trade_signals = await self.analyst.analyze(market_signals)
        self._log("analyst", f"{len(trade_signals)} trade signals generated")

        traded_this_cycle: set[str] = set()

        for signal in trade_signals[:5]:  # Step 3: Risk check + execute (top 5 per cycle)
            # Hard guard: one trade per market per cycle, no matter what
            if signal.market_id in traded_this_cycle:
                self._log("risk", f"SKIPPED duplicate market this cycle: {signal.market_id}")
                continue

            approved = await self.risk_manager.evaluate(signal, current_prices)
            if not approved:
                self._log("risk", f"REJECTED: {signal.market_id} ({signal.strategy})")
                continue

            self._log("risk", f"APPROVED: {signal.market_id}, size=${approved.position_size_suggestion:.2f}")

            # Step 4: Execute
            result = await self._execute_trade(approved, current_prices)
            if result:
                cycle_results.append(result)
                traded_this_cycle.add(signal.market_id)

        # Step 5: Check scalp cycle exits (TP tiers, trailing, stagnation)
        for trade in list(self.paper_engine.open_trades):
            if self.scalp_manager.has_cycle(trade.id):
                price = current_prices.get(trade.market_id, trade.entry_price)
                actions = self.scalp_manager.update_price(trade.id, price)
                for action in actions:
                    if action["action"] == "full_exit":
                        await self.paper_engine.execute_sell(
                            trade.id, price, reason=action["reason"]
                        )
                        self._log("scalper", f"Scalp #{trade.id} exit: {action['reason']}")
                    # partial_exit: log it but paper engine doesn't support partial yet
                    elif action["action"] == "partial_exit":
                        self._log(
                            "scalper",
                            f"Scalp #{trade.id} partial exit {action['pct']:.0%}: {action['reason']}"
                        )

        # Step 6: Check standard stop-losses and take-profits
        # Track open trades before to detect closures
        open_before = {t.id for t in self.paper_engine.open_trades}
        await self.paper_engine.check_stop_losses(current_prices)
        await self.paper_engine.check_take_profits(current_prices)
        open_after = {t.id for t in self.paper_engine.open_trades}

        # Feed closed trade results to risk manager for circuit breaker tracking
        closed_ids = open_before - open_after
        for closed_id in closed_ids:
            # Look up the P&L from the trade that was just closed
            pnl = await self._get_trade_pnl(closed_id)
            if pnl is not None:
                self.risk_manager.record_trade_result(pnl)
                self._log("executor", f"Trade #{closed_id} closed, P&L=${pnl:+.2f}")

        return cycle_results

    async def start(self, interval: Optional[int] = None):
        """Start continuous pipeline execution."""
        interval = interval or settings.scan_interval_seconds
        self._running = True
        self._log("executor", f"Pipeline started, interval={interval}s")

        while self._running:
            if self.risk_manager.is_halted:
                self._log("executor", f"Trading halted: {self.risk_manager.halt_reason}")
                await asyncio.sleep(interval)
                continue

            try:
                results = await self.run_pipeline_once()
                self._consecutive_failures = 0
                if results:
                    self._log("executor", f"Executed {len(results)} trades this cycle")
            except Exception as e:
                self._record_failure(e)
                self._consecutive_failures += 1
                if self._consecutive_failures >= 10:
                    self.risk_manager.halt(
                        f"Pipeline circuit breaker: {self._consecutive_failures} consecutive failures",
                        duration_minutes=15,
                    )
                    self._log("executor", f"AUTO-HALT: {self._consecutive_failures} consecutive pipeline failures")
                    self._consecutive_failures = 0

            await asyncio.sleep(interval)

    def stop(self):
        """Stop the pipeline."""
        self._running = False
        self._log("executor", "Pipeline stopped")

    async def halt(self):
        """Kill switch — stop all trading and cancel orders."""
        self.risk_manager.halt("Kill switch engaged")
        self._running = False
        self._log("executor", "KILL SWITCH — all trading halted")

        # In live mode, would cancel all open orders here
        if settings.trading_mode == TradingMode.LIVE:
            try:
                await self.client.cancel_all_orders()
                self._log("executor", "All open orders cancelled")
            except Exception as e:
                logger.error(f"Failed to cancel orders: {e}")

    def resume(self):
        """Resume after halt."""
        self.risk_manager.resume()
        self._log("executor", "Trading resumed")

    async def manual_buy(
        self,
        market_id: str,
        direction: str,
        amount: float,
    ) -> Optional[dict]:
        """Execute a manual trade."""
        from backend.models.trade import TradeDirection

        try:
            dir_enum = TradeDirection(direction)
        except ValueError:
            dir_enum = TradeDirection.BUY_YES if direction.upper() in ("YES", "BUY_YES") else TradeDirection.BUY_NO

        # Get current price
        market = await self.client.get_market(market_id)
        if not market:
            self._log("executor", f"Market not found: {market_id}")
            return None

        # Always use YES price — PnL/SL/TP logic is all YES-referenced
        price = market.outcome_yes_price

        trade = await self.paper_engine.execute_buy(
            market_id=market_id,
            direction=dir_enum,
            amount=amount,
            current_price=price,
            question=market.question,
            strategy="manual",
        )

        if trade:
            self._log("executor", f"Manual BUY: {direction} {market_id} ${amount:.2f}")
            return {
                "action": "buy",
                "trade_id": trade.id,
                "market_id": market_id,
                "direction": direction,
                "price": trade.entry_price,
                "amount": amount,
            }
        return None

    async def manual_sell(self, trade_id: int) -> Optional[dict]:
        """Close a position manually."""
        trade = next((t for t in self.paper_engine.open_trades if t.id == trade_id), None)
        if not trade:
            self._log("executor", f"Trade {trade_id} not found")
            return None

        market = await self.client.get_market(trade.market_id)
        price = market.outcome_yes_price if market else trade.entry_price

        closed = await self.paper_engine.execute_sell(trade_id, price, reason="manual")
        if closed:
            self._log("executor", f"Manual SELL: trade #{trade_id}, P&L=${closed.pnl:+.2f}")
            return {
                "action": "sell",
                "trade_id": trade_id,
                "exit_price": closed.exit_price,
                "pnl": closed.pnl,
            }
        return None

    async def _execute_trade(self, signal: TradeSignal, prices: dict[str, float]) -> Optional[dict]:
        """Execute an approved trade signal."""
        # Persist signal to database
        await self._save_signal(signal)

        if settings.trading_mode == TradingMode.PAPER:
            trade = await self.paper_engine.execute_buy(
                market_id=signal.market_id,
                direction=signal.direction,
                amount=signal.position_size_suggestion,
                current_price=signal.entry_price,
                strategy=signal.strategy,
                stop_loss=signal.stop_loss_price,
                target_price=signal.target_exit_price,
                confidence=signal.confidence,
            )
            if trade:
                # Register scalp cycle if this was a scalper trade
                if signal.strategy == "scalper":
                    self.scalp_manager.register_cycle(
                        trade_id=trade.id,
                        market_id=signal.market_id,
                        direction=signal.direction,
                        entry_price=trade.entry_price,
                        position_size=signal.position_size_suggestion,
                    )

                confirmed_by = " + ".join(signal.confirming_strategies) if signal.confirming_strategies else signal.strategy
                self._log(
                    "executor",
                    f"PAPER BUY: {signal.direction.value} {signal.market_id} "
                    f"@ {trade.entry_price:.4f}, ${signal.position_size_suggestion:.2f} "
                    f"[{confirmed_by}]"
                )
                return {
                    "action": "buy",
                    "trade_id": trade.id,
                    "market_id": signal.market_id,
                    "direction": signal.direction.value,
                    "price": trade.entry_price,
                    "amount": signal.position_size_suggestion,
                    "strategy": signal.strategy,
                    "mode": "paper",
                }

        elif settings.trading_mode == TradingMode.LIVE:
            # Live trading — place real order via py-clob-client
            try:
                from backend.models.trade import TradeDirection
                # Determine token_id: for YES orders use condition_id, NO uses the paired token
                # The market's condition_id is stored in signal.market_id for now
                token_id = signal.market_id  # TODO: map to actual YES/NO token_id from CLOB
                side = "BUY"  # We always buy (YES or NO shares)
                result = await self.client.place_order_clob(
                    token_id=token_id,
                    side=side,
                    amount_usdc=signal.position_size_suggestion,
                    price=signal.entry_price,
                )
                order_id = result.get("orderID", result.get("id", "unknown"))
                confirmed_by = " + ".join(signal.confirming_strategies) if signal.confirming_strategies else signal.strategy
                self._log(
                    "executor",
                    f"LIVE BUY: {signal.direction.value} {signal.market_id} "
                    f"@ {signal.entry_price:.4f}, ${signal.position_size_suggestion:.2f} "
                    f"[{confirmed_by}] orderID={order_id}"
                )
                return {
                    "action": "buy",
                    "order_id": order_id,
                    "market_id": signal.market_id,
                    "direction": signal.direction.value,
                    "price": signal.entry_price,
                    "amount": signal.position_size_suggestion,
                    "strategy": signal.strategy,
                    "mode": "live",
                }
            except Exception as e:
                logger.error(f"LIVE order failed for {signal.market_id}: {e}")
                self.risk_manager.record_api_error()
                return None

        return None

    async def _save_signal(self, signal: TradeSignal):
        """Persist trade signal to database."""
        try:
            async with async_session() as session:
                row = SignalRow(
                    market_id=signal.market_id,
                    direction=signal.direction.value,
                    confidence=signal.confidence,
                    strategy=signal.strategy,
                    entry_price=signal.entry_price,
                    target_price=signal.target_exit_price,
                    stop_loss=signal.stop_loss_price,
                    expected_value=signal.expected_value,
                    reasoning=signal.reasoning,
                    confirming_strategies=",".join(signal.confirming_strategies),
                    acted_on=True,
                )
                session.add(row)
                await session.commit()
        except Exception as e:
            logger.error(f"Failed to save signal: {e}")

    async def _get_trade_pnl(self, trade_id: int) -> float | None:
        """Look up PnL for a recently closed trade."""
        try:
            async with async_session() as session:
                from sqlalchemy import select
                result = await session.execute(
                    select(TradeRow.pnl).where(TradeRow.id == trade_id)
                )
                row = result.first()
                return row[0] if row else None
        except Exception as e:
            logger.error(f"Failed to get PnL for trade #{trade_id}: {e}")
            return None

    def _record_failure(self, exc: Exception):
        """Record a pipeline failure with full diagnostic context."""
        tb = traceback.format_exc()
        exc_type = type(exc).__name__

        # Determine which pipeline stage likely failed based on exception origin
        stage = "unknown"
        for frame in traceback.extract_tb(exc.__traceback__):
            if "scanner" in frame.filename:
                stage = "scanner"
            elif "analyst" in frame.filename:
                stage = "analyst"
            elif "risk_manager" in frame.filename:
                stage = "risk_manager"
            elif "paper_trading" in frame.filename:
                stage = "executor/paper_trading"
            elif "executor" in frame.filename:
                stage = "executor"

        context = {
            "open_positions": self.paper_engine.open_trade_count,
            "cash": round(self.paper_engine.cash, 2),
            "scan_count": self.scanner.scan_count,
        }

        entry = {
            "timestamp": datetime.utcnow().isoformat(),
            "stage": stage,
            "error_type": exc_type,
            "message": str(exc),
            "traceback": tb,
            "context": context,
        }

        self._error_log.append(entry)
        if len(self._error_log) > self._max_error_log_size:
            self._error_log = self._error_log[-self._max_error_log_size:]

        logger.error(f"Pipeline failure at [{stage}] — {exc_type}: {exc}\n{tb}")
        self._log("executor", f"FAILURE [{stage}] {exc_type}: {exc}")

    def _log(self, agent: str, message: str):
        """Add entry to activity log."""
        entry = {
            "timestamp": datetime.utcnow().isoformat(),
            "agent": agent,
            "message": message,
        }
        self._activity_log.append(entry)
        if len(self._activity_log) > self._max_log_size:
            self._activity_log = self._activity_log[-self._max_log_size:]

        logger.info(f"[{agent}] {message}")

        for cb in self._callbacks:
            try:
                cb(entry)
            except Exception:
                pass
