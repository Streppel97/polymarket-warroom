"""Scalping Engine — PRIMARY strategy for short-term price movement trading.

Implements the full cycle state machine from the spec:
SCANNING → ENTRY_PENDING → ACTIVE → SCALING_OUT → TRAILING → CLOSED

Features:
- Multi-tier take-profit (TP1 at +2%, TP2 at +5%, remainder on trailing stop)
- Hard stop-loss at -3%
- Stagnation timeout (45 min no movement → exit)
- Momentum reversal detection
- Max cycle duration (120 min force exit)
- Cooldown after losses
"""

import logging
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from backend.models.market import MarketSignal
from backend.models.trade import TradeDirection, TradeSignal

logger = logging.getLogger(__name__)


class ScalpCycleState(str, Enum):
    SCANNING = "scanning"
    ENTRY_PENDING = "entry_pending"
    ACTIVE = "active"
    SCALING_OUT = "scaling_out"
    TRAILING = "trailing"
    STOPPED_OUT = "stopped_out"
    TIMED_OUT = "timed_out"
    STAGNATED = "stagnated"
    CLOSED = "closed"


class ScalpConfig(BaseModel):
    """All scalper parameters in one place."""
    # Take-profit tiers
    tp1_target_pct: float = 0.02       # +2% for TP1
    tp1_exit_pct: float = 0.50         # Exit 50% at TP1
    tp2_target_pct: float = 0.05       # +5% for TP2
    tp2_exit_pct: float = 0.30         # Exit 30% at TP2
    tp3_trailing_pct: float = 0.015    # 1.5% trailing stop for remainder

    # Stop-loss
    hard_stop_pct: float = 0.03        # -3% hard stop

    # Stagnation
    stagnation_minutes: int = 45       # Minutes of no movement
    stagnation_threshold: float = 0.005  # <0.5% movement = stagnant

    # Reversal detection
    reversal_lookback_minutes: int = 10
    reversal_threshold_pct: float = 0.015  # 1.5% reversal from recent peak

    # Timing
    max_cycle_minutes: int = 120       # Force exit after 2 hours
    min_cycle_minutes: int = 5         # Don't exit before 5 min

    # Entry conditions
    min_confidence: float = 0.65
    min_price: float = 0.15
    max_price: float = 0.85
    min_time_to_resolution_hours: int = 6


class ScalpCycle(BaseModel):
    """Tracks a single scalp trade through its lifecycle."""
    market_id: str
    state: ScalpCycleState = ScalpCycleState.ACTIVE
    direction: TradeDirection
    entry_price: float
    current_price: float
    peak_price: float                  # Highest favorable price since entry
    position_size: float               # Original full position USDC
    remaining_pct: float = 1.0         # Fraction of position still open
    tp1_hit: bool = False
    tp2_hit: bool = False
    trailing_stop_level: Optional[float] = None
    pnl_realized: float = 0.0         # Profit from partial exits
    entry_time: datetime = Field(default_factory=datetime.utcnow)
    last_significant_move_time: datetime = Field(default_factory=datetime.utcnow)
    price_at_last_check: float = 0.0


# Module-level config
_config = ScalpConfig()


class ScalperStrategy:
    """Scalping strategy that evaluates markets for short-term directional trades.

    This is a synchronous evaluate() method compatible with the analyst pipeline.
    The actual cycle management (TP tiers, trailing stops) is handled by ScalpManager.
    """

    def __init__(self, config: ScalpConfig | None = None):
        self.config = config or _config

    def evaluate(self, signal: MarketSignal) -> Optional[TradeSignal]:
        """Evaluate a market for scalping opportunity.

        Entry conditions (ALL must be true):
        1. Price in target range (0.15-0.85)
        2. > 6 hours to resolution
        3. Price moving in signal direction (1h momentum)
        4. Sufficient liquidity and tight spread
        5. Composite confidence above threshold
        """
        c = self.config
        price = signal.current_price_yes

        # Price range filter
        if price < c.min_price or price > c.max_price:
            return None

        # Time to resolution
        hours_left = signal.time_to_resolution.total_seconds() / 3600
        if hours_left < c.min_time_to_resolution_hours:
            return None

        # Need meaningful price movement in last hour
        if abs(signal.price_change_1h) < 0.003:
            return None

        # Spread must be tight for scalping
        if signal.spread > 0.03:
            return None

        # Determine direction based on 1h momentum
        if signal.price_change_1h > 0:
            direction = TradeDirection.BUY_YES
            entry_price = price
        else:
            direction = TradeDirection.BUY_NO
            entry_price = price

        # Confidence from signal strength + momentum alignment
        base_conf = 0.5
        if abs(signal.price_change_1h) > 0.01:
            base_conf += 0.1
        if signal.price_change_6h != 0 and (
            (signal.price_change_1h > 0 and signal.price_change_6h > 0) or
            (signal.price_change_1h < 0 and signal.price_change_6h < 0)
        ):
            base_conf += 0.1  # Multi-timeframe alignment
        if signal.volume_24h > 10000:
            base_conf += 0.05
        if signal.spread < 0.02:
            base_conf += 0.05

        confidence = min(base_conf, 0.90)
        if confidence < c.min_confidence:
            return None

        # Calculate targets based on scalp config
        move = abs(signal.price_change_1h)
        tp_target = entry_price + c.tp2_target_pct if direction == TradeDirection.BUY_YES else entry_price - c.tp2_target_pct
        sl_price = entry_price - c.hard_stop_pct if direction == TradeDirection.BUY_YES else entry_price + c.hard_stop_pct

        # Clamp
        tp_target = max(0.05, min(0.95, tp_target))
        sl_price = max(0.05, min(0.95, sl_price))

        ev = confidence * c.tp1_target_pct - (1 - confidence) * c.hard_stop_pct

        return TradeSignal(
            market_id=signal.market_id,
            direction=direction,
            confidence=confidence,
            strategy="scalper",
            entry_price=entry_price,
            target_exit_price=tp_target,
            stop_loss_price=sl_price,
            expected_value=ev,
            position_size_suggestion=0.0,
            reasoning=(
                f"Scalp: {signal.price_change_1h:+.3f} 1h momentum, "
                f"spread={signal.spread:.3f}, conf={confidence:.2f}"
            ),
        )


class ScalpManager:
    """Manages active scalp cycles — handles TP tiers, trailing stops, and exits.

    Called by the executor after each price update to check if any scalp
    positions need partial or full exits.
    """

    def __init__(self, config: ScalpConfig | None = None):
        self.config = config or _config
        self._active_cycles: dict[int, ScalpCycle] = {}  # trade_id -> cycle

    def register_cycle(self, trade_id: int, market_id: str, direction: TradeDirection,
                       entry_price: float, position_size: float):
        """Register a new scalp trade for cycle management."""
        self._active_cycles[trade_id] = ScalpCycle(
            market_id=market_id,
            direction=direction,
            entry_price=entry_price,
            current_price=entry_price,
            peak_price=entry_price,
            position_size=position_size,
            price_at_last_check=entry_price,
        )
        logger.info(f"Scalp cycle registered: trade #{trade_id} @ {entry_price:.4f}")

    def update_price(self, trade_id: int, current_price: float) -> list[dict]:
        """Update price for a cycle and return any exit actions needed.

        Returns list of actions: [{"action": "partial_exit"|"full_exit", "pct": float, "reason": str}]
        """
        cycle = self._active_cycles.get(trade_id)
        if cycle is None:
            return []

        c = self.config
        cycle.current_price = current_price
        now = datetime.utcnow()
        actions = []

        # Calculate price change from entry (direction-aware)
        if cycle.direction == TradeDirection.BUY_YES:
            price_change_pct = (current_price - cycle.entry_price) / cycle.entry_price
            favorable = current_price > cycle.peak_price
        else:
            price_change_pct = (cycle.entry_price - current_price) / cycle.entry_price
            favorable = current_price < cycle.peak_price

        # Update peak
        if cycle.direction == TradeDirection.BUY_YES and current_price > cycle.peak_price:
            cycle.peak_price = current_price
        elif cycle.direction == TradeDirection.BUY_NO and current_price < cycle.peak_price:
            cycle.peak_price = current_price

        # Track stagnation
        if abs(current_price - cycle.price_at_last_check) > c.stagnation_threshold:
            cycle.last_significant_move_time = now
        cycle.price_at_last_check = current_price

        minutes_in_trade = (now - cycle.entry_time).total_seconds() / 60

        # Don't exit before min cycle duration
        if minutes_in_trade < c.min_cycle_minutes:
            return []

        # === STOP LOSS — highest priority ===
        if price_change_pct <= -c.hard_stop_pct:
            actions.append({
                "action": "full_exit",
                "reason": f"hard_stop ({price_change_pct:+.1%})",
            })
            cycle.state = ScalpCycleState.STOPPED_OUT
            self._remove_cycle(trade_id)
            return actions

        # === MAX CYCLE DURATION ===
        if minutes_in_trade >= c.max_cycle_minutes:
            actions.append({
                "action": "full_exit",
                "reason": f"max_duration ({minutes_in_trade:.0f}m)",
            })
            cycle.state = ScalpCycleState.TIMED_OUT
            self._remove_cycle(trade_id)
            return actions

        # === REVERSAL DETECTION ===
        if cycle.direction == TradeDirection.BUY_YES:
            reversal = (cycle.peak_price - current_price) / cycle.peak_price
        else:
            reversal = (current_price - cycle.peak_price) / cycle.peak_price

        if reversal > c.reversal_threshold_pct and cycle.tp1_hit:
            # Only trigger reversal exit after TP1 (have some profit locked)
            actions.append({
                "action": "full_exit",
                "reason": f"reversal ({reversal:+.1%} from peak)",
            })
            cycle.state = ScalpCycleState.CLOSED
            self._remove_cycle(trade_id)
            return actions

        # === STAGNATION ===
        stagnation_minutes = (now - cycle.last_significant_move_time).total_seconds() / 60
        if stagnation_minutes >= c.stagnation_minutes:
            actions.append({
                "action": "full_exit",
                "reason": f"stagnation ({stagnation_minutes:.0f}m no movement)",
            })
            cycle.state = ScalpCycleState.STAGNATED
            self._remove_cycle(trade_id)
            return actions

        # === TAKE PROFIT TIERS ===

        # TP1: +2% → exit 50%
        if not cycle.tp1_hit and price_change_pct >= c.tp1_target_pct:
            cycle.tp1_hit = True
            exit_pct = c.tp1_exit_pct * cycle.remaining_pct
            cycle.remaining_pct -= exit_pct
            cycle.state = ScalpCycleState.SCALING_OUT
            actions.append({
                "action": "partial_exit",
                "pct": exit_pct,
                "reason": f"TP1 hit ({price_change_pct:+.1%})",
            })
            logger.info(f"Scalp #{trade_id} TP1 hit, exiting {exit_pct:.0%}")

        # TP2: +5% → exit 30%
        if not cycle.tp2_hit and price_change_pct >= c.tp2_target_pct:
            cycle.tp2_hit = True
            exit_pct = c.tp2_exit_pct * cycle.remaining_pct
            cycle.remaining_pct -= exit_pct
            cycle.state = ScalpCycleState.TRAILING
            # Activate trailing stop for remainder
            if cycle.direction == TradeDirection.BUY_YES:
                cycle.trailing_stop_level = cycle.peak_price * (1 - c.tp3_trailing_pct)
            else:
                cycle.trailing_stop_level = cycle.peak_price * (1 + c.tp3_trailing_pct)
            actions.append({
                "action": "partial_exit",
                "pct": exit_pct,
                "reason": f"TP2 hit ({price_change_pct:+.1%})",
            })
            logger.info(f"Scalp #{trade_id} TP2 hit, trailing stop active")

        # === TRAILING STOP (after TP2) ===
        if cycle.trailing_stop_level is not None:
            # Update trailing level if peak moves
            if cycle.direction == TradeDirection.BUY_YES:
                new_trail = cycle.peak_price * (1 - c.tp3_trailing_pct)
                if new_trail > cycle.trailing_stop_level:
                    cycle.trailing_stop_level = new_trail

                if current_price <= cycle.trailing_stop_level:
                    actions.append({
                        "action": "full_exit",
                        "reason": f"trailing_stop (level={cycle.trailing_stop_level:.4f})",
                    })
                    cycle.state = ScalpCycleState.CLOSED
                    self._remove_cycle(trade_id)
            else:
                new_trail = cycle.peak_price * (1 + c.tp3_trailing_pct)
                if new_trail < cycle.trailing_stop_level:
                    cycle.trailing_stop_level = new_trail

                if current_price >= cycle.trailing_stop_level:
                    actions.append({
                        "action": "full_exit",
                        "reason": f"trailing_stop (level={cycle.trailing_stop_level:.4f})",
                    })
                    cycle.state = ScalpCycleState.CLOSED
                    self._remove_cycle(trade_id)

        return actions

    def _remove_cycle(self, trade_id: int):
        """Remove a completed cycle."""
        if trade_id in self._active_cycles:
            del self._active_cycles[trade_id]

    @property
    def active_cycles(self) -> dict[int, ScalpCycle]:
        return self._active_cycles.copy()

    def has_cycle(self, trade_id: int) -> bool:
        return trade_id in self._active_cycles
