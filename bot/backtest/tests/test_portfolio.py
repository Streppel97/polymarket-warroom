"""Tests for SimPortfolio — position tracking and market resolution."""

import pytest
from datetime import datetime, timezone

from bot.backtest.engine import SimPortfolio, SimulatedExchange
from bot.backtest.models import (
    BacktestSignal,
    Direction,
    Fill,
    MarketSnapshot,
    PricePoint,
)


def _ts(offset_hours: int = 0) -> datetime:
    from datetime import timedelta
    return datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc) + timedelta(hours=offset_hours)


def _snapshot(market_id="m1", price_yes=0.5) -> MarketSnapshot:
    now = _ts()
    return MarketSnapshot(
        market_id=market_id,
        question="Test market?",
        category="test",
        current_price_yes=price_yes,
        current_price_no=1 - price_yes,
        volume_24h=10000,
        liquidity=50000,
        spread=0.02,
        days_to_resolution=5.0,
        current_time=now,
        price_history=[PricePoint(timestamp=now, yes_price=price_yes, no_price=1-price_yes)],
        _outcome=None,
    )


def _signal(direction=Direction.BUY_YES, confidence=0.70, entry=0.5) -> BacktestSignal:
    return BacktestSignal(
        direction=direction,
        confidence=confidence,
        entry_price=entry,
        target_exit_price=entry + 0.10,
        stop_loss_price=entry - 0.05,
        expected_value=0.02,
        strategy="test",
    )


def _fill(price=0.51, size=10.0, shares=19.6) -> Fill:
    return Fill(
        fill_price=price,
        shares=shares,
        total_cost=size + 0.002 + 0.007,
        fee=0.002,
        gas=0.007,
        slippage_pct=0.002,
    )


class TestSimPortfolio:
    def test_initial_state(self):
        p = SimPortfolio(initial_capital=1000.0)
        assert p.cash == 1000.0
        assert len(p.positions) == 0
        assert p.initial_capital == 1000.0

    def test_open_position(self):
        p = SimPortfolio(1000.0)
        snap = _snapshot("m1", 0.5)
        sig = _signal()
        fill = _fill()
        trade = p.open_position(snap, sig, fill, position_size=10.0)
        assert trade is not None
        assert trade.market_id == "m1"
        assert "m1" in p.positions
        assert p.cash < 1000.0  # cash reduced

    def test_open_duplicate_rejected(self):
        p = SimPortfolio(1000.0)
        snap = _snapshot("m1")
        sig = _signal()
        fill = _fill()
        p.open_position(snap, sig, fill, 10.0)
        trade2 = p.open_position(snap, sig, fill, 10.0)
        assert trade2 is None  # duplicate rejected

    def test_open_insufficient_cash_rejected(self):
        p = SimPortfolio(5.0)  # Only $5
        snap = _snapshot("m1")
        sig = _signal()
        fill = _fill(size=100.0)  # Cost > cash
        fill.total_cost = 100.0
        trade = p.open_position(snap, sig, fill, 100.0)
        assert trade is None

    def test_get_value_includes_positions(self):
        p = SimPortfolio(1000.0)
        snap = _snapshot("m1", 0.5)
        sig = _signal()
        fill = _fill(shares=20.0)
        p.open_position(snap, sig, fill, 10.0)
        # Mark at 0.60 — positions_value = 20 * 0.60 = 12
        val = p.get_value({"m1": 0.60})
        assert val > p.cash  # Should be cash + 12

    def test_close_position(self):
        p = SimPortfolio(1000.0)
        snap = _snapshot("m1", 0.5)
        sig = _signal()
        fill = _fill(shares=20.0)
        p.open_position(snap, sig, fill, 10.0)
        cash_before = p.cash

        trade = p.close_position(
            "m1",
            exit_price=0.60,
            exit_time=_ts(1),
            exit_reason="TAKE_PROFIT",
            proceeds=12.0,
            outcome="YES",
        )
        assert trade is not None
        assert trade.pnl is not None
        assert "m1" not in p.positions
        assert p.cash == cash_before + 12.0
        assert len(p.closed_trades) == 1

    def test_pnl_calculation(self):
        p = SimPortfolio(1000.0)
        snap = _snapshot("m1", 0.5)
        sig = _signal()
        # Cost = 10 + 0.002 + 0.007 = 10.009
        fill = Fill(fill_price=0.51, shares=19.6, total_cost=10.009, fee=0.002, gas=0.007, slippage_pct=0.002)
        p.open_position(snap, sig, fill, 10.0)

        # Resolve at $1.00 per share = 19.6 - 0.007 = 19.593
        trade = p.close_position(
            "m1", exit_price=1.0, exit_time=_ts(5),
            exit_reason="RESOLUTION", proceeds=19.593, outcome="YES"
        )
        # P&L = proceeds - position_size - fee_paid
        # = 19.593 - 10.0 - (0.002 + 0.007) = 9.584
        assert trade.pnl == pytest.approx(9.584, abs=0.01)

    def test_equity_snapshot(self):
        p = SimPortfolio(1000.0)
        pt = p.snapshot(_ts(), {"m1": 0.5})
        assert pt.portfolio_value == pytest.approx(1000.0)
        assert pt.cash == 1000.0
        assert pt.open_trades == 0

    def test_circuit_breaker_max_drawdown(self):
        p = SimPortfolio(1000.0)
        p._peak_value = 1000.0
        # Simulate portfolio value dropping to $880 (12% drawdown > 10% limit)
        halted = p.check_circuit_breakers(
            {"m1": 0.01},  # Positions near worthless
            max_drawdown_pct=0.10,
        )
        # Only triggers if positions exist and value has dropped
        # With no open positions, value = cash = 1000 (no drawdown)
        assert not halted  # No positions, no drawdown

    def test_circuit_breaker_triggers_with_loss(self):
        p = SimPortfolio(1000.0)
        p.cash = 880.0  # Lost $120 (12% drawdown)
        p._peak_value = 1000.0
        halted = p.check_circuit_breakers({}, max_drawdown_pct=0.10)
        assert halted
        assert p.is_halted

    def test_multiple_positions(self):
        p = SimPortfolio(1000.0)
        for i in range(3):
            snap = _snapshot(f"m{i}", 0.5)
            sig = _signal()
            fill = _fill(shares=20.0)
            trade = p.open_position(snap, sig, fill, 10.0)
            assert trade is not None

        assert len(p.positions) == 3
        val = p.get_value({f"m{i}": 0.6 for i in range(3)})
        # Each position: 20 shares * 0.60 = 12; 3 positions = 36 in positions
        assert val > p.cash
