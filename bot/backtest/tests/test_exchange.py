"""Tests for SimulatedExchange fill logic."""

import pytest
from bot.backtest.engine import SimulatedExchange
from bot.backtest.models import Direction


@pytest.fixture
def exchange():
    return SimulatedExchange(taker_fee=0.0002, gas_cost=0.007)


class TestFillBuy:
    def test_basic_buy_yes(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.50, size_usd=100, liquidity=10000)
        assert fill is not None
        assert fill.fill_price > 0.50  # slippage increases price
        assert fill.fill_price < 0.60  # slippage bounded
        assert fill.fee > 0
        assert fill.gas == 0.007
        assert fill.shares > 0
        assert fill.total_cost > 100  # includes fee + gas

    def test_basic_buy_no(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_NO, price=0.50, size_usd=100, liquidity=10000)
        assert fill is not None
        assert fill.fill_price > 0.50

    def test_zero_price_rejected(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.0, size_usd=100, liquidity=10000)
        assert fill is None

    def test_full_price_rejected(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_YES, price=1.0, size_usd=100, liquidity=10000)
        assert fill is None

    def test_zero_size_rejected(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=0, liquidity=10000)
        assert fill is None

    def test_high_impact_slippage(self, exchange):
        # Buying 20% of available liquidity — should have significant slippage
        fill_small = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=10, liquidity=10000)
        fill_large = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=2000, liquidity=10000)
        assert fill_large.slippage_pct > fill_small.slippage_pct

    def test_zero_liquidity_uses_default_slippage(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=100, liquidity=0)
        assert fill is not None
        assert fill.slippage_pct == pytest.approx(0.003)

    def test_slippage_capped_at_5pct(self, exchange):
        # Enormous order relative to liquidity
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=1_000_000, liquidity=1000)
        assert fill is not None
        assert fill.slippage_pct <= 0.05

    def test_fee_calculation(self, exchange):
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=1000, liquidity=1_000_000)
        expected_fee = 1000 * 0.0002
        assert fill.fee == pytest.approx(expected_fee, rel=0.01)

    def test_shares_calculation(self, exchange):
        # With very low slippage, shares ≈ size / price
        fill = exchange.fill_buy(Direction.BUY_YES, price=0.5, size_usd=100, liquidity=1_000_000)
        expected_shares = 100 / fill.fill_price
        assert fill.shares == pytest.approx(expected_shares, rel=0.001)


class TestFillSell:
    def test_basic_sell(self, exchange):
        fill = exchange.fill_sell(
            Direction.BUY_YES,
            fill_price_entry=0.50,
            current_price=0.70,
            shares=100,
            liquidity=10000,
        )
        assert fill is not None
        assert fill.fill_price < 0.70  # slippage reduces exit price

    def test_zero_shares_rejected(self, exchange):
        fill = exchange.fill_sell(Direction.BUY_YES, 0.5, 0.7, 0, liquidity=10000)
        assert fill is None


class TestResolvePosition:
    def test_yes_wins_buyyyes(self, exchange):
        proceeds = exchange.resolve_position(Direction.BUY_YES, shares=100, outcome="YES")
        assert proceeds == pytest.approx(100 - 0.007)

    def test_no_wins_buyyes(self, exchange):
        proceeds = exchange.resolve_position(Direction.BUY_YES, shares=100, outcome="NO")
        assert proceeds == 0.0

    def test_no_wins_buyno(self, exchange):
        proceeds = exchange.resolve_position(Direction.BUY_NO, shares=100, outcome="NO")
        assert proceeds == pytest.approx(100 - 0.007)

    def test_yes_wins_buyno(self, exchange):
        proceeds = exchange.resolve_position(Direction.BUY_NO, shares=100, outcome="YES")
        assert proceeds == 0.0
