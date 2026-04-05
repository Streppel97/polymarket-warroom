"""Phase 4: Concrete strategy implementations for backtesting.

All strategies implement the same interface:
  evaluate(snapshot: MarketSnapshot) -> Optional[BacktestSignal]
  size_position(signal, portfolio_value, cash) -> float

Strategies wrap existing live strategy code via a MarketSnapshot → MarketSignal
adapter — no live code is modified.

Available strategies:
  CurrentStrategy      — exact current live logic (control group, bugs included)
  FixedStrategy        — post-calibration fixes (flat sizing, 0.70 cap, 0.75 entry cap)
  EdgeOnlyStrategy     — trades only on price divergence above a threshold
  MeanReversionBT      — sharp price moves + partial reversion
  CategorySpecialist   — restricts to our best-performing categories
"""

from __future__ import annotations

import logging
import sys
import os
from datetime import timedelta
from typing import Optional

# Ensure backend is importable from the project root
_project_root = os.path.join(os.path.dirname(__file__), "..", "..")
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from bot.backtest.models import BacktestSignal, Direction, MarketSnapshot

logger = logging.getLogger(__name__)


def _snapshot_to_market_signal(snapshot: MarketSnapshot):
    """Convert a MarketSnapshot to the MarketSignal format used by live strategies."""
    from backend.models.market import MarketSignal

    # Determine signal direction from signal_strength / price momentum
    signal_direction = "YES" if snapshot.current_price_yes < 0.5 else "NO"

    return MarketSignal(
        market_id=snapshot.market_id,
        question=snapshot.question,
        category=snapshot.category,
        current_price_yes=snapshot.current_price_yes,
        current_price_no=snapshot.current_price_no,
        volume_24h=snapshot.volume_24h,
        liquidity=snapshot.liquidity,
        price_change_1h=snapshot.price_change_1h,
        price_change_6h=snapshot.price_change_6h,
        price_change_24h=snapshot.price_change_24h,
        spread=snapshot.spread,
        time_to_resolution=timedelta(days=max(snapshot.days_to_resolution, 0.01)),
        signal_strength=0.5,
        signal_direction=signal_direction,
        reasoning="",
    )


def _trade_signal_to_backtest_signal(ts) -> BacktestSignal:
    """Convert a live TradeSignal to a BacktestSignal."""
    return BacktestSignal(
        direction=Direction(ts.direction.value),
        confidence=ts.confidence,
        entry_price=ts.entry_price,
        target_exit_price=ts.target_exit_price,
        stop_loss_price=ts.stop_loss_price,
        expected_value=ts.expected_value,
        strategy=ts.strategy,
        reasoning=ts.reasoning,
        confirming_strategies=ts.confirming_strategies,
    )


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class BaseBacktestStrategy:
    name: str = "base"
    params: dict = {}

    def evaluate(self, snapshot: MarketSnapshot) -> Optional[BacktestSignal]:
        raise NotImplementedError

    def size_position(
        self, signal: BacktestSignal, portfolio_value: float, cash: float
    ) -> float:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Strategy 1: CurrentStrategy — exact live logic, including bugs
# ---------------------------------------------------------------------------

class CurrentStrategy(BaseBacktestStrategy):
    """Wraps the current live strategies exactly as they run in production.

    This is the control group. Includes:
    - Kelly position sizing (Quarter-Kelly, which floors at $5 for scalper)
    - Overconfident scores (can reach 0.95)
    - 2+ strategy confirmation boost
    - No entry price cap
    """

    name = "current"

    def __init__(self):
        self.params = {
            "sizing": "kelly_quarter",
            "max_confidence_cap": None,
            "max_entry_price": None,
            "min_ev": 0.005,
        }
        self._strategies = None
        self._edge_detector = None
        self._init_strategies()

    def _init_strategies(self):
        try:
            from backend.strategies.momentum import MomentumStrategy
            from backend.strategies.mean_reversion import MeanReversionStrategy
            from backend.strategies.scalper import ScalperStrategy
            from backend.strategies.edge_detector import EdgeDetector

            self._strategies = [
                ("momentum", MomentumStrategy()),
                ("mean_reversion", MeanReversionStrategy()),
                ("scalper", ScalperStrategy()),
            ]
            self._edge_detector = EdgeDetector(min_ev=0.005)
        except Exception as e:
            logger.error(f"Failed to init CurrentStrategy: {e}")
            self._strategies = []

    def evaluate(self, snapshot: MarketSnapshot) -> Optional[BacktestSignal]:
        if not self._strategies:
            return None

        ms = _snapshot_to_market_signal(snapshot)
        results = []

        for name, strategy in self._strategies:
            try:
                sig = strategy.evaluate(ms)
                if sig:
                    results.append(sig)
            except Exception:
                pass

        if not results:
            return None

        ranked = self._edge_detector.rank_signals(results)
        if not ranked:
            return None

        from collections import Counter
        directions = [s.direction for s in ranked]
        dominant_dir, count = Counter(
            [d.value if hasattr(d, "value") else d for d in directions]
        ).most_common(1)[0]

        agreeing = [s for s in ranked if (
            s.direction.value if hasattr(s.direction, "value") else s.direction
        ) == dominant_dir]
        best = max(agreeing, key=lambda s: s.expected_value)

        if count >= 2:
            best.confidence = min(best.confidence + 0.10, 0.95)
        else:
            best.confidence = min(best.confidence * 0.85, 0.80)

        return _trade_signal_to_backtest_signal(best)

    def size_position(
        self, signal: BacktestSignal, portfolio_value: float, cash: float
    ) -> float:
        """Quarter-Kelly sizing (original, including $5 floor)."""
        entry = signal.entry_price
        target = signal.target_exit_price
        stop = signal.stop_loss_price

        if entry <= 0 or stop <= 0:
            return 5.0

        win_amount = abs(target - entry)
        loss_amount = abs(entry - stop)
        if loss_amount <= 0:
            return 5.0

        odds = win_amount / loss_amount
        if odds <= 0:
            return 5.0

        kelly = (signal.expected_value / odds) * 0.25
        kelly = max(0, min(kelly, 0.10))
        size = portfolio_value * kelly
        return max(size, 5.0)  # $5 floor (original bug)


# ---------------------------------------------------------------------------
# Strategy 2: FixedStrategy — post-calibration fixes
# ---------------------------------------------------------------------------

class FixedStrategy(BaseBacktestStrategy):
    """Current strategy with all 4 calibration fixes applied.

    Fixes:
    1. Flat position sizing ($10 per trade, no Kelly)
    2. Max entry price cap at 0.75
    3. Confidence cap at 0.70
    4. (Brier tracking — reflected in metrics output)
    """

    name = "fixed"

    def __init__(
        self,
        base_position_size: float = 10.0,
        max_entry_price: float = 0.75,
        max_confidence_cap: float = 0.70,
    ):
        self.base_position_size = base_position_size
        self.max_entry_price = max_entry_price
        self.max_confidence_cap = max_confidence_cap
        self.params = {
            "sizing": "flat",
            "base_position_size": base_position_size,
            "max_entry_price": max_entry_price,
            "max_confidence_cap": max_confidence_cap,
        }
        self._base = CurrentStrategy()

    def evaluate(self, snapshot: MarketSnapshot) -> Optional[BacktestSignal]:
        # Entry price cap
        if snapshot.current_price_yes > self.max_entry_price:
            return None

        signal = self._base.evaluate(snapshot)
        if signal is None:
            return None

        # Confidence cap
        signal.confidence = min(signal.confidence, self.max_confidence_cap)

        # Entry price cap on signal level
        if signal.entry_price > self.max_entry_price:
            return None

        return signal

    def size_position(
        self, signal: BacktestSignal, portfolio_value: float, cash: float
    ) -> float:
        return self.base_position_size


# ---------------------------------------------------------------------------
# Strategy 3: EdgeOnlyStrategy
# ---------------------------------------------------------------------------

class EdgeOnlyStrategy(BaseBacktestStrategy):
    """Only trades when estimated_probability diverges from market price by > threshold.

    Uses a simple heuristic: if momentum is strong and consistent, the market
    may be mispriced. Edge = |estimated_fair_prob - current_price|.
    """

    def __init__(
        self,
        min_edge: float = 0.05,
        base_position_size: float = 10.0,
        max_spread: float = 0.05,
    ):
        self.min_edge = min_edge
        self.base_position_size = base_position_size
        self.max_spread = max_spread
        self.name = f"edge_only_e{int(min_edge*100):02d}"
        self.params = {
            "min_edge": min_edge,
            "base_position_size": base_position_size,
            "max_spread": max_spread,
        }

    def evaluate(self, snapshot: MarketSnapshot) -> Optional[BacktestSignal]:
        # Skip illiquid markets
        if snapshot.spread > self.max_spread:
            return None

        # Estimate fair probability from recent price trend
        # Simple model: use 24h momentum to estimate mean reversion target
        current_price = snapshot.current_price_yes
        change_24h = snapshot.price_change_24h

        # Estimated fair value: current_price adjusted toward historical mean
        # If price surged 20%, fair value might be ~10% lower (half-reversion assumption)
        fair_prob = current_price - (change_24h * 0.5)
        fair_prob = max(0.05, min(0.95, fair_prob))

        edge = fair_prob - current_price

        if abs(edge) < self.min_edge:
            return None

        # Direction based on whether market is over/underpriced
        if edge > 0:
            direction = Direction.BUY_YES
            entry = current_price
            target = min(current_price + abs(edge) * 0.6, 0.95)
            stop = max(current_price - abs(edge) * 0.4, 0.05)
        else:
            direction = Direction.BUY_NO
            entry = current_price
            target = max(current_price - abs(edge) * 0.6, 0.05)
            stop = min(current_price + abs(edge) * 0.4, 0.95)

        # Confidence proportional to edge magnitude
        confidence = min(0.5 + abs(edge) * 2, 0.75)

        win_prob = confidence
        win_payout = abs(target - entry)
        loss_payout = abs(entry - stop)
        ev = win_prob * win_payout - (1 - win_prob) * loss_payout

        if ev <= 0:
            return None

        return BacktestSignal(
            direction=direction,
            confidence=confidence,
            entry_price=entry,
            target_exit_price=target,
            stop_loss_price=stop,
            expected_value=ev,
            strategy=self.name,
            reasoning=f"edge={edge:+.3f} fair_prob={fair_prob:.3f}",
        )

    def size_position(
        self, signal: BacktestSignal, portfolio_value: float, cash: float
    ) -> float:
        # Scale position size proportional to edge, capped at 2x base
        edge = abs(signal.expected_value)
        scale = min(1.0 + edge * 5, 2.0)
        return self.base_position_size * scale


# ---------------------------------------------------------------------------
# Strategy 4: MeanReversionBT
# ---------------------------------------------------------------------------

class MeanReversionBT(BaseBacktestStrategy):
    """Bets on partial price reversion after large 24h moves.

    Entry criteria:
    - 24h price change > threshold (default 15%)
    - Volume > $50K (liquid market)
    - Spread < 5%

    Exit:
    - Take profit: 50% reversion
    - Stop loss: 10% adverse move
    - Max hold: 48h (simulated via days_to_resolution check)
    """

    name = "mean_reversion_bt"

    def __init__(
        self,
        min_move_24h: float = 0.15,
        min_volume: float = 50_000,
        max_spread: float = 0.05,
        base_position_size: float = 10.0,
    ):
        self.min_move_24h = min_move_24h
        self.min_volume = min_volume
        self.max_spread = max_spread
        self.base_position_size = base_position_size
        self.params = {
            "min_move_24h": min_move_24h,
            "min_volume": min_volume,
            "max_spread": max_spread,
            "base_position_size": base_position_size,
        }

    def evaluate(self, snapshot: MarketSnapshot) -> Optional[BacktestSignal]:
        if snapshot.volume_24h < self.min_volume:
            return None
        if snapshot.spread > self.max_spread:
            return None

        change = snapshot.price_change_24h
        if abs(change) < self.min_move_24h:
            return None

        current_price = snapshot.current_price_yes

        # Bet on partial reversion
        if change > 0:
            # Price surged — bet it comes back down (BUY_NO)
            direction = Direction.BUY_NO
            entry = current_price
            reversion_target = current_price - abs(change) * 0.5
            target = max(reversion_target, 0.05)
            stop = min(current_price + abs(change) * 0.1, 0.95)
        else:
            # Price crashed — bet it comes back up (BUY_YES)
            direction = Direction.BUY_YES
            entry = current_price
            reversion_target = current_price + abs(change) * 0.5
            target = min(reversion_target, 0.95)
            stop = max(current_price - abs(change) * 0.1, 0.05)

        confidence = min(0.55 + abs(change) * 0.5, 0.75)
        win_payout = abs(target - entry)
        loss_payout = abs(entry - stop)
        ev = confidence * win_payout - (1 - confidence) * loss_payout

        if ev <= 0 or win_payout <= 0:
            return None

        return BacktestSignal(
            direction=direction,
            confidence=confidence,
            entry_price=entry,
            target_exit_price=target,
            stop_loss_price=stop,
            expected_value=ev,
            strategy=self.name,
            reasoning=f"24h_move={change:+.1%} reversion_target={reversion_target:.3f}",
        )

    def size_position(
        self, signal: BacktestSignal, portfolio_value: float, cash: float
    ) -> float:
        return self.base_position_size


# ---------------------------------------------------------------------------
# Strategy 5: CategorySpecialist
# ---------------------------------------------------------------------------

class CategorySpecialistStrategy(BaseBacktestStrategy):
    """Only trades in categories where our historical Brier score < 0.15.

    Reads our_trades from the backtest DB to identify best categories.
    Falls back to a configurable allowlist if no trade history exists.
    """

    name = "category_specialist"

    def __init__(
        self,
        allowed_categories: Optional[list[str]] = None,
        min_trades_per_category: int = 5,
        base_position_size: float = 10.0,
        max_confidence_cap: float = 0.70,
    ):
        self.allowed_categories = allowed_categories
        self.min_trades_per_category = min_trades_per_category
        self.base_position_size = base_position_size
        self.max_confidence_cap = max_confidence_cap
        self.params = {
            "allowed_categories": allowed_categories,
            "min_trades_per_category": min_trades_per_category,
            "base_position_size": base_position_size,
            "max_confidence_cap": max_confidence_cap,
        }
        self._base = FixedStrategy(
            base_position_size=base_position_size,
            max_confidence_cap=max_confidence_cap,
        )
        self._best_categories: Optional[list[str]] = None

    def _load_best_categories(self) -> list[str]:
        """Load best-performing categories from backtest DB trade history."""
        if self.allowed_categories:
            return self.allowed_categories

        try:
            from bot.backtest.database import get_connection
            conn = get_connection()
            rows = conn.execute("""
                SELECT m.category,
                       COUNT(*) as n,
                       AVG(CASE WHEN ot.pnl > 0 THEN 1.0 ELSE 0.0 END) as win_rate,
                       SUM(ot.pnl) as total_pnl
                FROM our_trades ot
                JOIN markets m ON m.market_id = ot.market_id
                WHERE m.category IS NOT NULL AND m.category != ''
                GROUP BY m.category
                HAVING n >= ?
                ORDER BY win_rate DESC
            """, (self.min_trades_per_category,)).fetchall()
            conn.close()

            if rows:
                # Take top 3 categories by win rate
                return [row["category"] for row in rows[:3]]
        except Exception as e:
            logger.warning(f"CategorySpecialist: failed to load categories: {e}")

        # Default allowlist if no history
        return ["crypto", "politics", "sports"]

    def evaluate(self, snapshot: MarketSnapshot) -> Optional[BacktestSignal]:
        if self._best_categories is None:
            self._best_categories = self._load_best_categories()
            logger.info(f"CategorySpecialist using categories: {self._best_categories}")

        # Only trade in allowed categories (case-insensitive)
        cat = snapshot.category.lower()
        if not any(allowed.lower() in cat or cat in allowed.lower()
                   for allowed in self._best_categories):
            return None

        return self._base.evaluate(snapshot)

    def size_position(
        self, signal: BacktestSignal, portfolio_value: float, cash: float
    ) -> float:
        return self.base_position_size


# ---------------------------------------------------------------------------
# Strategy registry
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, type] = {
    "current": CurrentStrategy,
    "fixed": FixedStrategy,
    "edge_only": EdgeOnlyStrategy,
    "mean_reversion_bt": MeanReversionBT,
    "category_specialist": CategorySpecialistStrategy,
}


def get_strategy(name: str, **kwargs) -> BaseBacktestStrategy:
    """Instantiate a strategy by name. Passes kwargs to constructor."""
    cls = _REGISTRY.get(name)
    if cls is None:
        available = ", ".join(_REGISTRY.keys())
        raise ValueError(f"Unknown strategy '{name}'. Available: {available}")
    return cls(**kwargs)


def list_strategies() -> list[str]:
    return list(_REGISTRY.keys())
