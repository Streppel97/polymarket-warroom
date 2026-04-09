"""Risk Manager Agent — position sizing, exposure limits, circuit breakers, and kill switch.

Circuit breakers (from research):
- Daily loss limit: -5% portfolio → HALT until manual resume
- Consecutive losses: 5 in a row → HALT for 2 hours
- Hourly loss limit: -2% in last hour → HALT for 1 hour
- Rolling win rate floor: 20-trade win rate <40% → HALT until manual resume
- Max drawdown from peak: -10% → HALT until manual resume
- API errors: 3 in 5 min → HALT (connectivity issue)

Cooldowns:
- 10 min after a losing trade
- 30 min after 3 consecutive losses
"""

import glob
import json
import logging
import math
import os
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select, func

from backend.config import settings
from backend.db.database import TradeRow, async_session
from backend.models.trade import TradeSignal
from backend.services.paper_trading import PaperTradingEngine

logger = logging.getLogger(__name__)


class RiskManager:
    """Enforces risk limits, circuit breakers, and calculates position sizes."""

    def __init__(self, paper_engine: PaperTradingEngine):
        self.paper_engine = paper_engine
        self._halted = False
        self._halt_reason = ""
        self._halt_until: Optional[datetime] = None  # Timed halt (auto-resume)

        # Tracking for circuit breakers
        self._consecutive_losses = 0
        self._last_trade_time: Optional[datetime] = None
        self._last_trade_was_loss = False
        self._cooldown_until: Optional[datetime] = None
        self._peak_portfolio_value = paper_engine.initial_balance
        self._api_errors: list[datetime] = []

    @property
    def is_halted(self) -> bool:
        # Check timed halt expiry
        if self._halt_until and datetime.utcnow() >= self._halt_until:
            self._halted = False
            self._halt_until = None
            self._halt_reason = ""
            logger.info("Timed halt expired, trading resumed")
        return self._halted

    @property
    def halt_reason(self) -> str:
        return self._halt_reason

    def halt(self, reason: str = "manual", duration_minutes: int = 0):
        """Engage halt. duration_minutes=0 means halt until manual resume."""
        self._halted = True
        self._halt_reason = reason
        if duration_minutes > 0:
            self._halt_until = datetime.utcnow() + timedelta(minutes=duration_minutes)
            logger.warning(f"RISK HALT ({duration_minutes}m): {reason}")
        else:
            self._halt_until = None
            logger.warning(f"RISK HALT (permanent): {reason}")

    def resume(self):
        """Resume trading after halt."""
        self._halted = False
        self._halt_reason = ""
        self._halt_until = None
        self._consecutive_losses = 0
        logger.info("Trading resumed")

    def record_trade_result(self, pnl: float):
        """Track trade outcomes for circuit breakers and cooldowns."""
        now = datetime.utcnow()
        self._last_trade_time = now

        if pnl <= 0:
            self._consecutive_losses += 1
            self._last_trade_was_loss = True

            # Cooldown: 10 min after any loss
            self._cooldown_until = now + timedelta(minutes=10)

            # Cooldown: 30 min after 3 consecutive losses
            if self._consecutive_losses >= 3:
                self._cooldown_until = now + timedelta(minutes=30)
                logger.warning(f"Extended cooldown: {self._consecutive_losses} consecutive losses")

            # Circuit breaker: 5 consecutive losses → halt 2 hours
            if self._consecutive_losses >= 5:
                self.halt("5 consecutive losses", duration_minutes=120)
        else:
            self._consecutive_losses = 0
            self._last_trade_was_loss = False
            self._cooldown_until = None

    def record_api_error(self):
        """Track API errors for connectivity circuit breaker."""
        now = datetime.utcnow()
        self._api_errors.append(now)
        # Keep only last 5 minutes
        cutoff = now - timedelta(minutes=5)
        self._api_errors = [t for t in self._api_errors if t > cutoff]

        if len(self._api_errors) >= 3:
            self.halt("3+ API errors in 5 minutes (connectivity issue)", duration_minutes=15)

    def _is_in_cooldown(self) -> bool:
        """Check if we're in a post-loss cooldown period."""
        if self._cooldown_until is None:
            return False
        if datetime.utcnow() >= self._cooldown_until:
            self._cooldown_until = None
            return False
        return True

    async def evaluate(
        self,
        signal: TradeSignal,
        current_prices: dict[str, float],
        category: str = "",
    ) -> Optional[TradeSignal]:
        """Evaluate a trade signal against risk rules and circuit breakers."""
        if self.is_halted:
            logger.info(f"Trade rejected (halted: {self._halt_reason}): {signal.market_id}")
            return None

        # Check cooldown
        if self._is_in_cooldown():
            remaining = (self._cooldown_until - datetime.utcnow()).total_seconds() / 60
            logger.info(f"Trade rejected (cooldown, {remaining:.0f}m left): {signal.market_id}")
            return None

        portfolio_value = self.paper_engine.get_total_value(current_prices)

        # Update peak for drawdown tracking
        if portfolio_value > self._peak_portfolio_value:
            self._peak_portfolio_value = portfolio_value

        # === CIRCUIT BREAKERS ===

        # 1. Daily loss limit: -5% → permanent halt
        daily_loss = await self._get_daily_loss()
        if daily_loss <= -(portfolio_value * settings.daily_loss_limit_pct):
            self.halt(f"Daily loss limit hit: ${daily_loss:.2f}")
            return None

        # 2. Hourly loss limit: -2% → halt 1 hour
        hourly_loss = await self._get_hourly_loss()
        hourly_limit = portfolio_value * 0.02
        if hourly_loss <= -hourly_limit:
            self.halt(f"Hourly loss limit hit: ${hourly_loss:.2f}", duration_minutes=60)
            return None

        # 3. Rolling win rate floor: 20-trade win rate <40% → permanent halt
        rolling_wr = await self._get_rolling_win_rate(window=20)
        if rolling_wr is not None and rolling_wr < 0.40:
            self.halt(f"Rolling 20-trade win rate too low: {rolling_wr:.0%}")
            return None

        # 4. Max drawdown from peak: -10% → permanent halt
        drawdown_pct = (portfolio_value - self._peak_portfolio_value) / self._peak_portfolio_value
        if drawdown_pct <= -0.10:
            self.halt(f"Max drawdown from peak: {drawdown_pct:.1%} (peak=${self._peak_portfolio_value:.2f})")
            return None

        # === POSITION LIMITS ===

        # Check total exposure
        positions_value = self.paper_engine.get_positions_value(current_prices)
        current_exposure = positions_value / portfolio_value if portfolio_value > 0 else 0
        if current_exposure >= settings.max_exposure_pct:
            logger.info(
                f"Trade rejected (exposure {current_exposure:.1%} >= "
                f"{settings.max_exposure_pct:.1%}): {signal.market_id}"
            )
            return None

        # Check category concentration
        if category:
            cat_count = sum(
                1 for t in self.paper_engine.open_trades
                if t.market_id == signal.market_id
            )
            if cat_count >= 3:
                logger.info(f"Trade rejected (category limit): {signal.market_id}")
                return None

        # Check duplicate position — one position per market only
        existing = [t for t in self.paper_engine.open_trades if t.market_id == signal.market_id]
        if len(existing) >= 1:
            logger.info(f"Trade rejected (duplicate): {signal.market_id}")
            return None

        # Entry price cap — never buy shares priced above max_entry_price
        if signal.entry_price > settings.max_entry_price:
            logger.info(
                f"SKIPPED: entry price {signal.entry_price:.3f} exceeds "
                f"max_entry_price {settings.max_entry_price:.2f} for {signal.market_id}"
            )
            return None

        # Position sizing
        if settings.use_confidence_sizing:
            # Quarter-Kelly: sizes positions based on confidence + EV.
            # Disabled by default — confidence-based sizing produced negative EV in
            # 80-90% bucket. Re-enable after LLM calibration is live and Brier score <0.15.
            position_size = self._calculate_position_size(signal, portfolio_value)
        else:
            # Flat sizing: same dollar amount per trade regardless of confidence.
            position_size = settings.base_position_size
            logger.debug(
                f"Flat sizing: ${position_size:.2f} for {signal.market_id} "
                f"(confidence={signal.confidence:.2f} ignored)"
            )

        # Cap at max single position
        max_position = portfolio_value * settings.max_position_pct
        position_size = min(position_size, max_position)

        # Ensure per-trade max loss is within 2%
        max_loss = portfolio_value * 0.02
        loss_ratio = abs(signal.entry_price - signal.stop_loss_price) / signal.entry_price
        if loss_ratio > 0:
            potential_loss = position_size * loss_ratio
            if potential_loss > max_loss and position_size > 0:
                position_size = max_loss / loss_ratio

        # Check available cash
        position_size = min(position_size, self.paper_engine.cash * 0.95)

        if position_size < 5:
            logger.info(f"Trade rejected (size too small: ${position_size:.2f}): {signal.market_id}")
            return None

        # Remaining exposure room
        remaining_exposure = (settings.max_exposure_pct * portfolio_value) - positions_value
        position_size = min(position_size, remaining_exposure)

        if position_size < 5:
            return None

        signal.position_size_suggestion = round(position_size, 2)
        logger.info(
            f"Trade APPROVED: {signal.market_id} {signal.direction.value} "
            f"size=${position_size:.2f}, EV={signal.expected_value:.4f}"
        )
        return signal

    def _calculate_position_size(self, signal: TradeSignal, portfolio_value: float) -> float:
        """Brier-penalized Kelly sizing (MarketRegimeNet formula).

        f_raw = 2p - 1  (raw Kelly fraction from confidence)
        alpha = max(0, 1 - c * brier_rmse / |f_raw|)  (calibration penalty)
        f_safe = alpha * f_raw  (penalized fraction)

        When Brier score is poor (high RMSE), alpha → 0 → near-zero size automatically.
        Falls back to quarter-Kelly if brier_kelly_enabled=False.
        Only called when settings.use_confidence_sizing=True.
        """
        p = signal.confidence
        if p <= 0 or p >= 1:
            return 0

        if getattr(settings, "brier_kelly_enabled", True):
            f_raw = 2 * p - 1
            if abs(f_raw) < 1e-6:
                return 0

            brier_rmse = self._load_latest_brier_rmse()
            if brier_rmse is not None:
                c = getattr(settings, "brier_kelly_penalty", 2.0)
                alpha = max(0.0, 1.0 - c * brier_rmse / abs(f_raw))
            else:
                alpha = 1.0  # no penalty until calibration data available

            f_safe = alpha * f_raw
            f_safe = max(0.0, min(f_safe, settings.max_position_pct))

            logger.debug(
                f"Brier-Kelly: p={p:.3f}, f_raw={f_raw:.3f}, "
                f"brier_rmse={brier_rmse}, alpha={alpha:.3f}, f_safe={f_safe:.4f}"
            )
            return portfolio_value * f_safe
        else:
            # Legacy quarter-Kelly
            edge = signal.expected_value
            win_amount = abs(signal.target_exit_price - signal.entry_price)
            loss_amount = abs(signal.entry_price - signal.stop_loss_price)
            if loss_amount <= 0:
                return 0
            odds = win_amount / loss_amount
            if odds <= 0:
                return 0
            kelly = (edge / odds) * 0.25
            kelly = max(0, min(kelly, 0.1))
            return portfolio_value * kelly

    def _load_latest_brier_rmse(self) -> Optional[float]:
        """Load the most recent Brier RMSE from data/daily/*/metrics.json."""
        try:
            base_dir = os.path.join(os.path.dirname(__file__), "..", "..", "data", "daily")
            pattern = os.path.join(base_dir, "*", "metrics.json")
            files = sorted(glob.glob(pattern))
            if not files:
                return None
            latest = files[-1]
            with open(latest) as f:
                data = json.load(f)
            # brier_rmse if pre-computed, otherwise sqrt(brier_score)
            rmse = data.get("brier_rmse")
            if rmse is None:
                brier = (
                    data.get("brier_score_rolling_200")
                    or data.get("brier_score_today")
                    or data.get("brier_score")
                )
                if brier is not None:
                    rmse = math.sqrt(float(brier))
            if rmse is not None:
                return float(rmse)
        except Exception as e:
            logger.debug(f"Could not load Brier RMSE: {e}")
        return None

    async def _get_daily_loss(self) -> float:
        """Get total realized P&L for today."""
        today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            async with async_session() as session:
                result = await session.execute(
                    select(func.sum(TradeRow.pnl)).where(
                        TradeRow.closed_at >= today_start,
                        TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                    )
                )
                return result.scalar() or 0.0
        except Exception:
            return 0.0

    async def _get_hourly_loss(self) -> float:
        """Get total realized P&L for the last hour."""
        hour_ago = datetime.utcnow() - timedelta(hours=1)
        try:
            async with async_session() as session:
                result = await session.execute(
                    select(func.sum(TradeRow.pnl)).where(
                        TradeRow.closed_at >= hour_ago,
                        TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                    )
                )
                return result.scalar() or 0.0
        except Exception:
            return 0.0

    async def get_live_gate_status(self) -> dict:
        """Return the status of the 3-gate live trading unlock system."""
        brier_rmse = self._load_latest_brier_rmse()
        brier_ok = brier_rmse is not None and brier_rmse < math.sqrt(settings.live_gate_brier_threshold)

        # 30-day win rate from closed trades
        pnls = None
        try:
            async with async_session() as session:
                since = datetime.utcnow() - timedelta(days=30)
                result = await session.execute(
                    select(TradeRow.pnl).where(
                        TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                        TradeRow.closed_at >= since,
                    )
                )
                pnls = [r[0] or 0.0 for r in result.all()]
                wr_30d = sum(1 for p in pnls if p > 0) / len(pnls) if pnls else None
        except Exception:
            wr_30d = None

        wr_ok = wr_30d is not None and wr_30d >= settings.live_gate_win_rate_threshold
        manual_ok = getattr(settings, "live_trading_confirmed", False)

        all_open = brier_ok and wr_ok and manual_ok

        return {
            "gates_open": all_open,
            "current_mode": settings.trading_mode.value,
            "gates": {
                "brier_calibration": {
                    "passed": brier_ok,
                    "current": round(brier_rmse, 4) if brier_rmse is not None else None,
                    "threshold": f"RMSE < {math.sqrt(settings.live_gate_brier_threshold):.4f} "
                                 f"(Brier < {settings.live_gate_brier_threshold})",
                },
                "win_rate_30d": {
                    "passed": wr_ok,
                    "current": round(wr_30d, 4) if wr_30d is not None else None,
                    "threshold": f">= {settings.live_gate_win_rate_threshold:.0%}",
                    "trade_count": len(pnls) if pnls is not None else 0,
                },
                "manual_confirmation": {
                    "passed": manual_ok,
                    "note": "Set LIVE_TRADING_CONFIRMED=true in .env to enable",
                },
            },
        }

    async def _get_rolling_win_rate(self, window: int = 20) -> float | None:
        """Get win rate of the last N closed trades. Returns None if fewer than N trades."""
        try:
            async with async_session() as session:
                result = await session.execute(
                    select(TradeRow.pnl).where(
                        TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                    ).order_by(TradeRow.closed_at.desc()).limit(window)
                )
                pnls = [row[0] or 0.0 for row in result.all()]

            if len(pnls) < window:
                return None

            wins = sum(1 for p in pnls if p > 0)
            return wins / len(pnls)
        except Exception:
            return None
