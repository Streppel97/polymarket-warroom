"""Shared data models for the backtesting engine.

MarketSnapshot   — what a strategy sees at a given point in time (no future data)
BacktestSignal   — a strategy's output (direction + confidence + prices)
BacktestTrade    — a completed simulated trade
EquityPoint      — portfolio value at a point in time
Fill             — result of a simulated order execution
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Direction(str, Enum):
    BUY_YES = "BUY_YES"
    BUY_NO = "BUY_NO"


@dataclass
class PricePoint:
    timestamp: datetime
    yes_price: float
    no_price: float
    volume_24h: float = 0.0
    spread: float = 0.02
    liquidity: float = 0.0


@dataclass
class MarketSnapshot:
    """What a strategy sees at simulation time current_time.

    IMPORTANT: price_history only contains points up to current_time.
    outcome is NEVER present — accessing it is a data leakage violation.
    """
    market_id: str
    question: str
    category: str
    current_price_yes: float
    current_price_no: float
    volume_24h: float
    liquidity: float
    spread: float
    days_to_resolution: float
    current_time: datetime
    price_history: list[PricePoint] = field(default_factory=list)

    # Internal — never expose to strategies
    _outcome: Optional[str] = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        # Safety check: no future leakage
        for pt in self.price_history:
            assert pt.timestamp <= self.current_time, (
                f"LEAKAGE: price point {pt.timestamp} is after current_time {self.current_time}"
            )

    @property
    def price_change_1h(self) -> float:
        return self._price_change_over(hours=1)

    @property
    def price_change_6h(self) -> float:
        return self._price_change_over(hours=6)

    @property
    def price_change_24h(self) -> float:
        return self._price_change_over(hours=24)

    def _price_change_over(self, hours: int) -> float:
        from datetime import timedelta
        if len(self.price_history) < 2:
            return 0.0
        cutoff = self.current_time - timedelta(hours=hours)
        past = [p for p in self.price_history if p.timestamp <= cutoff]
        if not past:
            return 0.0
        past_price = past[-1].yes_price
        if past_price <= 0:
            return 0.0
        return (self.current_price_yes - past_price) / past_price


@dataclass
class BacktestSignal:
    direction: Direction
    confidence: float
    entry_price: float
    target_exit_price: float
    stop_loss_price: float
    expected_value: float
    strategy: str
    reasoning: str = ""
    confirming_strategies: list[str] = field(default_factory=list)


@dataclass
class Fill:
    fill_price: float
    shares: float
    total_cost: float
    fee: float
    gas: float
    slippage_pct: float


@dataclass
class BacktestTrade:
    trade_id: int
    market_id: str
    question: str
    category: str
    direction: Direction
    strategy: str
    confidence: float
    entry_price: float
    entry_time: datetime
    position_size: float
    shares: float
    fee_paid: float
    stop_loss: float
    target_price: float
    exit_price: Optional[float] = None
    exit_time: Optional[datetime] = None
    pnl: Optional[float] = None
    exit_reason: str = ""
    outcome: Optional[str] = None


@dataclass
class EquityPoint:
    timestamp: datetime
    portfolio_value: float
    cash: float
    positions_value: float
    open_trades: int


@dataclass
class BacktestResult:
    strategy_name: str
    start_date: datetime
    end_date: datetime
    initial_capital: float
    trades: list[BacktestTrade]
    equity_curve: list[EquityPoint]
    params: dict = field(default_factory=dict)
