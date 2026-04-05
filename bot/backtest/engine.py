"""Phase 2: Backtesting engine core.

BacktestEngine
├── DataFeed          — serves historical price data chronologically, no leakage
├── StrategyRunner    — runs strategy logic against each market snapshot
├── SimulatedExchange — fills orders with realistic fees + slippage
├── SimPortfolio      — tracks positions, cash, P&L
└── BacktestEngine    — orchestrates the full simulation loop
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Iterator, Optional

from bot.backtest.database import get_connection, get_price_history
from bot.backtest.models import (
    BacktestResult,
    BacktestSignal,
    BacktestTrade,
    Direction,
    EquityPoint,
    Fill,
    MarketSnapshot,
    PricePoint,
)

logger = logging.getLogger(__name__)

# Polymarket taker fee: 2 bps per side
TAKER_FEE = 0.0002
# Polygon gas cost per transaction (~$0.007)
GAS_COST = 0.007


# ---------------------------------------------------------------------------
# DataFeed
# ---------------------------------------------------------------------------

class DataFeed:
    """Serves market snapshots chronologically with no future leakage.

    Iterates through resolved markets from the backtest DB, yielding
    (timestamp, list[MarketSnapshot]) batches ordered by time.
    """

    def __init__(
        self,
        market_ids: Optional[list[str]] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        min_price_points: int = 5,
    ):
        self.market_ids = market_ids
        self.start_date = start_date
        self.end_date = end_date
        self.min_price_points = min_price_points
        self._current_time: Optional[datetime] = None

    @property
    def current_time(self) -> Optional[datetime]:
        return self._current_time

    def iter_snapshots(self) -> Iterator[tuple[datetime, list[MarketSnapshot]]]:
        """Yield (timestamp, snapshots) batches in chronological order."""
        conn = get_connection()

        # Build market query
        where = ["1=1"]
        params: list = []
        if self.market_ids:
            placeholders = ",".join("?" * len(self.market_ids))
            where.append(f"m.market_id IN ({placeholders})")
            params.extend(self.market_ids)
        if self.start_date:
            where.append("m.resolution_date >= ?")
            params.append(self.start_date.strftime("%Y-%m-%d"))
        if self.end_date:
            where.append("m.resolution_date <= ?")
            params.append(self.end_date.strftime("%Y-%m-%d"))

        markets = conn.execute(f"""
            SELECT m.market_id, m.question, m.category, m.outcome,
                   m.resolution_date, m.volume, m.liquidity,
                   COUNT(ph.id) AS price_points
            FROM markets m
            JOIN price_history ph ON ph.market_id = m.market_id
            WHERE {' AND '.join(where)}
            GROUP BY m.market_id
            HAVING price_points >= ?
            ORDER BY m.resolution_date ASC
        """, params + [self.min_price_points]).fetchall()

        logger.info(f"DataFeed: {len(markets)} markets with sufficient history")

        # Load all price history, group by timestamp bucket (hourly)
        # timeline: dict[timestamp_str] -> list of (market_row, price_row)
        timeline: dict[str, list] = defaultdict(list)

        market_history: dict[str, list[PricePoint]] = {}
        market_meta: dict[str, dict] = {}

        for mrow in markets:
            mid = mrow["market_id"]
            market_meta[mid] = dict(mrow)
            rows = get_price_history(conn, mid)
            history = []
            for ph in rows:
                try:
                    ts = datetime.fromisoformat(ph["timestamp"].replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                except (ValueError, AttributeError):
                    continue

                # Apply date filters
                if self.start_date and ts < self.start_date:
                    continue
                if self.end_date and ts > self.end_date:
                    continue

                history.append(PricePoint(
                    timestamp=ts,
                    yes_price=ph["yes_price"] or 0.5,
                    no_price=ph["no_price"] or 0.5,
                    volume_24h=ph["volume_24h"] or 0,
                    spread=ph["spread"] or 0.02,
                    liquidity=ph["liquidity"] or 0,
                ))

                bucket = ts.strftime("%Y-%m-%dT%H:00:00+00:00")
                timeline[bucket].append(mid)

            if history:
                market_history[mid] = history

        conn.close()

        if not timeline:
            logger.warning("DataFeed: no price data in range")
            return

        for ts_str in sorted(timeline.keys()):
            try:
                current_time = datetime.fromisoformat(ts_str)
            except ValueError:
                continue

            self._current_time = current_time
            snapshots = []

            for mid in set(timeline[ts_str]):
                if mid not in market_history or mid not in market_meta:
                    continue

                meta = market_meta[mid]
                history = market_history[mid]

                # No-leakage: only history up to current_time
                visible_history = [p for p in history if p.timestamp <= current_time]
                if not visible_history:
                    continue

                current_point = visible_history[-1]

                # Calculate days to resolution
                days_to_res = 1.0
                try:
                    if meta["resolution_date"]:
                        res_date = datetime.strptime(
                            meta["resolution_date"], "%Y-%m-%d"
                        ).replace(tzinfo=timezone.utc)
                        delta = (res_date - current_time).total_seconds() / 86400
                        days_to_res = max(0.0, delta)
                except (ValueError, TypeError):
                    pass

                # Assert no leakage before yielding
                assert all(p.timestamp <= current_time for p in visible_history), \
                    "DataFeed leakage detected!"

                snapshot = MarketSnapshot(
                    market_id=mid,
                    question=meta["question"],
                    category=meta["category"] or "",
                    current_price_yes=current_point.yes_price,
                    current_price_no=current_point.no_price,
                    volume_24h=current_point.volume_24h or meta["volume"] or 0,
                    liquidity=current_point.liquidity or meta["liquidity"] or 0,
                    spread=current_point.spread,
                    days_to_resolution=days_to_res,
                    current_time=current_time,
                    price_history=visible_history,
                    _outcome=meta["outcome"],
                )
                snapshots.append(snapshot)

            if snapshots:
                yield current_time, snapshots


# ---------------------------------------------------------------------------
# SimulatedExchange
# ---------------------------------------------------------------------------

class SimulatedExchange:
    """Simulates realistic order execution with fees and slippage."""

    def __init__(
        self,
        taker_fee: float = TAKER_FEE,
        gas_cost: float = GAS_COST,
    ):
        self.taker_fee = taker_fee
        self.gas_cost = gas_cost

    def _calc_slippage(self, size_usd: float, liquidity: float) -> float:
        """Linear slippage model. Returns fraction."""
        if liquidity <= 0:
            return 0.003  # 0.3% default when no liquidity data
        impact = size_usd / max(liquidity, 1.0)
        if impact > 0.10:
            # More than 10% of available liquidity — significant impact
            return min(impact * 0.5, 0.05)  # up to 5% slippage
        elif impact > 0.01:
            return impact * 0.3  # moderate
        return 0.001  # 0.1% base slippage

    def fill_buy(
        self,
        direction: Direction,
        price: float,
        size_usd: float,
        liquidity: float = 0,
    ) -> Optional[Fill]:
        """Simulate buying `size_usd` worth of YES or NO shares."""
        if price <= 0 or price >= 1.0 or size_usd <= 0:
            return None

        slippage = self._calc_slippage(size_usd, liquidity)
        # Slippage increases fill price (you pay more than quoted)
        fill_price = min(price * (1 + slippage), 0.99)
        fee = size_usd * self.taker_fee
        gas = self.gas_cost

        total_cost = size_usd + fee + gas
        shares = size_usd / fill_price  # shares acquired for the USD spent

        return Fill(
            fill_price=fill_price,
            shares=shares,
            total_cost=total_cost,
            fee=fee,
            gas=gas,
            slippage_pct=slippage,
        )

    def fill_sell(
        self,
        direction: Direction,
        fill_price_entry: float,
        current_price: float,
        shares: float,
        liquidity: float = 0,
    ) -> Optional[Fill]:
        """Simulate selling `shares` at current_price. Returns Fill for exit."""
        if shares <= 0:
            return None

        size_usd = shares * current_price
        slippage = self._calc_slippage(size_usd, liquidity)
        # Slippage decreases exit price (you receive less than quoted)
        exit_price = max(current_price * (1 - slippage), 0.01)
        fee = size_usd * self.taker_fee
        gas = self.gas_cost
        gross_proceeds = shares * exit_price
        net_proceeds = gross_proceeds - fee - gas

        return Fill(
            fill_price=exit_price,
            shares=shares,
            total_cost=net_proceeds,  # negative cost = proceeds
            fee=fee,
            gas=gas,
            slippage_pct=slippage,
        )

    def resolve_position(
        self,
        direction: Direction,
        shares: float,
        outcome: str,
    ) -> float:
        """Resolve a market position at settlement. Returns net proceeds."""
        # YES shares: $1.00 if outcome=YES, $0.00 if NO
        # NO shares: $1.00 if outcome=NO,  $0.00 if YES
        if direction == Direction.BUY_YES:
            wins = (outcome == "YES")
        else:
            wins = (outcome == "NO")

        gross = shares * 1.0 if wins else 0.0
        # No slippage at resolution, but gas still applies
        return max(gross - self.gas_cost, 0) if gross > 0 else 0.0


# ---------------------------------------------------------------------------
# SimPortfolio
# ---------------------------------------------------------------------------

class SimPortfolio:
    """Tracks positions, cash, and equity curve during simulation."""

    def __init__(self, initial_capital: float = 1000.0):
        self.initial_capital = initial_capital
        self.cash = initial_capital
        self.positions: dict[str, BacktestTrade] = {}  # market_id -> trade
        self.closed_trades: list[BacktestTrade] = []
        self.equity_curve: list[EquityPoint] = []
        self._trade_counter = 0

        # Circuit breakers
        self._peak_value = initial_capital
        self._halted = False
        self._halt_reason = ""

    @property
    def is_halted(self) -> bool:
        return self._halted

    def get_value(self, current_prices: dict[str, float]) -> float:
        """Mark-to-market portfolio value."""
        positions_value = sum(
            t.shares * current_prices.get(t.market_id, t.entry_price)
            for t in self.positions.values()
        )
        return self.cash + positions_value

    def snapshot(self, timestamp: datetime, current_prices: dict[str, float]) -> EquityPoint:
        positions_value = sum(
            t.shares * current_prices.get(t.market_id, t.entry_price)
            for t in self.positions.values()
        )
        total = self.cash + positions_value
        pt = EquityPoint(
            timestamp=timestamp,
            portfolio_value=total,
            cash=self.cash,
            positions_value=positions_value,
            open_trades=len(self.positions),
        )
        self.equity_curve.append(pt)
        # Update peak for drawdown tracking
        if total > self._peak_value:
            self._peak_value = total
        return pt

    def check_circuit_breakers(
        self,
        current_prices: dict[str, float],
        daily_loss_limit_pct: float = 0.05,
        max_drawdown_pct: float = 0.10,
    ) -> bool:
        """Returns True if trading should be halted."""
        if self._halted:
            return True
        value = self.get_value(current_prices)
        drawdown = (value - self._peak_value) / self._peak_value
        if drawdown <= -max_drawdown_pct:
            self._halted = True
            self._halt_reason = f"Max drawdown {drawdown:.1%}"
            logger.warning(f"BACKTEST HALT: {self._halt_reason}")
            return True
        return False

    def open_position(
        self,
        snapshot: MarketSnapshot,
        signal: BacktestSignal,
        fill: Fill,
        position_size: float,
    ) -> Optional[BacktestTrade]:
        """Record a new open position. Returns trade or None if rejected."""
        if snapshot.market_id in self.positions:
            return None  # One position per market
        if fill.total_cost > self.cash:
            return None  # Not enough cash

        self._trade_counter += 1
        trade = BacktestTrade(
            trade_id=self._trade_counter,
            market_id=snapshot.market_id,
            question=snapshot.question,
            category=snapshot.category,
            direction=signal.direction,
            strategy=signal.strategy,
            confidence=signal.confidence,
            entry_price=fill.fill_price,
            entry_time=snapshot.current_time,
            position_size=position_size,
            shares=fill.shares,
            fee_paid=fill.fee + fill.gas,
            stop_loss=signal.stop_loss_price,
            target_price=signal.target_exit_price,
        )
        self.positions[snapshot.market_id] = trade
        self.cash -= fill.total_cost
        return trade

    def close_position(
        self,
        market_id: str,
        exit_price: float,
        exit_time: datetime,
        exit_reason: str,
        proceeds: float,
        outcome: Optional[str] = None,
    ) -> Optional[BacktestTrade]:
        """Close an open position and record P&L."""
        trade = self.positions.pop(market_id, None)
        if trade is None:
            return None

        trade.exit_price = exit_price
        trade.exit_time = exit_time
        trade.exit_reason = exit_reason
        trade.outcome = outcome
        # P&L = proceeds from sale/resolution minus original cost
        trade.pnl = proceeds - trade.position_size - trade.fee_paid
        self.cash += proceeds
        self.closed_trades.append(trade)
        return trade


# ---------------------------------------------------------------------------
# BacktestEngine
# ---------------------------------------------------------------------------

class BacktestEngine:
    """Orchestrates the full simulation loop."""

    def __init__(
        self,
        strategy,
        initial_capital: float = 1000.0,
        max_position_pct: float = 0.05,
        max_exposure_pct: float = 0.40,
        daily_loss_limit_pct: float = 0.05,
        max_drawdown_pct: float = 0.10,
        max_entry_price: float = 0.75,
        taker_fee: float = TAKER_FEE,
        gas_cost: float = GAS_COST,
        market_ids: Optional[list[str]] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ):
        self.strategy = strategy
        self.portfolio = SimPortfolio(initial_capital)
        self.exchange = SimulatedExchange(taker_fee, gas_cost)
        self.feed = DataFeed(
            market_ids=market_ids,
            start_date=start_date,
            end_date=end_date,
        )
        self.initial_capital = initial_capital
        self.max_position_pct = max_position_pct
        self.max_exposure_pct = max_exposure_pct
        self.daily_loss_limit_pct = daily_loss_limit_pct
        self.max_drawdown_pct = max_drawdown_pct
        self.max_entry_price = max_entry_price

    def run(self) -> BacktestResult:
        """Execute the full backtest simulation. Returns BacktestResult."""
        logger.info(
            f"Starting backtest: strategy={self.strategy.name}, "
            f"capital=${self.initial_capital:.0f}"
        )

        start_date = None
        end_date = None
        snapshots_seen = 0
        signals_generated = 0
        trades_attempted = 0
        trades_opened = 0

        for timestamp, snapshots in self.feed.iter_snapshots():
            if start_date is None:
                start_date = timestamp
            end_date = timestamp

            # Build current price map for portfolio valuation
            current_prices = {
                s.market_id: s.current_price_yes for s in snapshots
            }

            # Take equity snapshot
            self.portfolio.snapshot(timestamp, current_prices)

            # Check circuit breakers
            if self.portfolio.check_circuit_breakers(
                current_prices, self.daily_loss_limit_pct, self.max_drawdown_pct
            ):
                continue

            # Check SL/TP/resolution for open positions
            self._check_exits(snapshots)

            # Evaluate strategies and open new positions
            portfolio_value = self.portfolio.get_value(current_prices)
            positions_value = sum(
                t.shares * current_prices.get(t.market_id, t.entry_price)
                for t in self.portfolio.positions.values()
            )
            current_exposure = positions_value / portfolio_value if portfolio_value > 0 else 0

            if current_exposure < self.max_exposure_pct:
                for snapshot in snapshots:
                    snapshots_seen += 1
                    # Skip if we already have a position in this market
                    if snapshot.market_id in self.portfolio.positions:
                        continue
                    # Skip if market resolves too soon
                    if snapshot.days_to_resolution < 0.1:
                        continue

                    signal = self.strategy.evaluate(snapshot)
                    if signal is None:
                        continue
                    signals_generated += 1
                    trades_attempted += 1

                    trade = self._try_open(snapshot, signal, portfolio_value)
                    if trade:
                        trades_opened += 1

        # Final resolution: close any remaining positions at market outcome
        self._resolve_remaining()

        logger.info(
            f"Backtest complete: {trades_opened} trades opened "
            f"({signals_generated} signals from {snapshots_seen} snapshots)"
        )

        return BacktestResult(
            strategy_name=self.strategy.name,
            start_date=start_date or datetime.now(timezone.utc),
            end_date=end_date or datetime.now(timezone.utc),
            initial_capital=self.initial_capital,
            trades=self.portfolio.closed_trades,
            equity_curve=self.portfolio.equity_curve,
            params=getattr(self.strategy, "params", {}),
        )

    def _try_open(
        self,
        snapshot: MarketSnapshot,
        signal: BacktestSignal,
        portfolio_value: float,
    ) -> Optional[BacktestTrade]:
        """Validate signal and open position if acceptable."""
        # Entry price cap
        if signal.entry_price > self.max_entry_price:
            return None

        # Position size
        position_size = self.strategy.size_position(signal, portfolio_value, self.portfolio.cash)
        max_size = portfolio_value * self.max_position_pct
        position_size = min(position_size, max_size)
        position_size = min(position_size, self.portfolio.cash * 0.95)

        if position_size < 1.0:
            return None

        fill = self.exchange.fill_buy(
            signal.direction,
            signal.entry_price,
            position_size,
            snapshot.liquidity,
        )
        if fill is None:
            return None

        return self.portfolio.open_position(snapshot, signal, fill, position_size)

    def _check_exits(self, snapshots: list[MarketSnapshot]) -> None:
        """Check stop loss, take profit, and resolution exits."""
        for snapshot in snapshots:
            trade = self.portfolio.positions.get(snapshot.market_id)
            if trade is None:
                continue

            current_price = snapshot.current_price_yes

            # Market resolved — exit at resolution
            if snapshot.days_to_resolution <= 0 and snapshot._outcome:
                proceeds = self.exchange.resolve_position(
                    trade.direction, trade.shares, snapshot._outcome
                )
                self.portfolio.close_position(
                    snapshot.market_id,
                    exit_price=1.0 if (
                        (trade.direction == Direction.BUY_YES and snapshot._outcome == "YES") or
                        (trade.direction == Direction.BUY_NO and snapshot._outcome == "NO")
                    ) else 0.0,
                    exit_time=snapshot.current_time,
                    exit_reason="RESOLUTION",
                    proceeds=proceeds,
                    outcome=snapshot._outcome,
                )
                continue

            # Direction-aware SL/TP
            if trade.direction == Direction.BUY_YES:
                hit_tp = current_price >= trade.target_price
                hit_sl = current_price <= trade.stop_loss
            else:  # BUY_NO
                hit_tp = current_price <= trade.target_price
                hit_sl = current_price >= trade.stop_loss

            if hit_sl or hit_tp:
                reason = "TAKE_PROFIT" if hit_tp else "STOP_LOSS"
                fill = self.exchange.fill_sell(
                    trade.direction, trade.entry_price, current_price,
                    trade.shares, snapshot.liquidity,
                )
                if fill:
                    self.portfolio.close_position(
                        snapshot.market_id,
                        exit_price=fill.fill_price,
                        exit_time=snapshot.current_time,
                        exit_reason=reason,
                        proceeds=fill.total_cost,
                        outcome=snapshot._outcome,
                    )

    def _resolve_remaining(self) -> None:
        """Force-close any positions still open at end of simulation."""
        conn = get_connection()
        for market_id, trade in list(self.portfolio.positions.items()):
            outcome_row = conn.execute(
                "SELECT outcome FROM markets WHERE market_id = ?", (market_id,)
            ).fetchone()
            outcome = outcome_row["outcome"] if outcome_row else None

            if outcome:
                proceeds = self.exchange.resolve_position(
                    trade.direction, trade.shares, outcome
                )
                exit_price = 1.0 if (
                    (trade.direction == Direction.BUY_YES and outcome == "YES") or
                    (trade.direction == Direction.BUY_NO and outcome == "NO")
                ) else 0.0
            else:
                # Unknown outcome — exit at current entry (neutral)
                proceeds = trade.position_size
                exit_price = trade.entry_price
                outcome = "UNKNOWN"

            self.portfolio.close_position(
                market_id,
                exit_price=exit_price,
                exit_time=trade.entry_time,
                exit_reason="END_OF_SIMULATION",
                proceeds=proceeds,
                outcome=outcome,
            )
        conn.close()
