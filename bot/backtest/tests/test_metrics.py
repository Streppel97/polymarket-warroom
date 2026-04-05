"""Tests for MetricsCollector — Brier score, Sharpe, calibration table."""

import math
import pytest
from datetime import datetime, timezone, timedelta

from bot.backtest.metrics import MetricsCollector, _bootstrap_pnl_ci
from bot.backtest.models import BacktestResult, BacktestTrade, Direction, EquityPoint


def _ts(days: int = 0) -> datetime:
    return datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=days)


def _make_trade(
    trade_id: int,
    pnl: float,
    confidence: float = 0.75,
    direction: Direction = Direction.BUY_YES,
) -> BacktestTrade:
    return BacktestTrade(
        trade_id=trade_id,
        market_id=f"m{trade_id}",
        question="Test?",
        category="test",
        direction=direction,
        strategy="test",
        confidence=confidence,
        entry_price=0.5,
        entry_time=_ts(0),
        position_size=10.0,
        shares=20.0,
        fee_paid=0.01,
        stop_loss=0.45,
        target_price=0.60,
        exit_price=0.60 if pnl > 0 else 0.45,
        exit_time=_ts(1),
        pnl=pnl,
        exit_reason="TAKE_PROFIT" if pnl > 0 else "STOP_LOSS",
        outcome="YES" if pnl > 0 else "NO",
    )


def _make_result(trades: list[BacktestTrade]) -> BacktestResult:
    equity = [
        EquityPoint(
            timestamp=_ts(i),
            portfolio_value=1000 + sum(t.pnl or 0 for t in trades[:i+1]),
            cash=800.0,
            positions_value=200.0,
            open_trades=0,
        )
        for i in range(max(len(trades), 2))
    ]
    return BacktestResult(
        strategy_name="test",
        start_date=_ts(0),
        end_date=_ts(len(trades)),
        initial_capital=1000.0,
        trades=trades,
        equity_curve=equity,
    )


class TestBrierScore:
    def test_perfect_calibration(self):
        # High confidence always wins
        trades = [_make_trade(i, pnl=1.0, confidence=0.90) for i in range(10)]
        m = MetricsCollector(_make_result(trades))
        bs = m.brier_score()
        # Outcome = 1.0, conf = 0.90: error = (0.90 - 1.0)^2 = 0.01
        assert bs == pytest.approx(0.01, abs=0.001)

    def test_worst_calibration(self):
        # High confidence always loses
        trades = [_make_trade(i, pnl=-1.0, confidence=0.90) for i in range(10)]
        m = MetricsCollector(_make_result(trades))
        bs = m.brier_score()
        # Outcome = 0.0, conf = 0.90: error = (0.90 - 0.0)^2 = 0.81
        assert bs == pytest.approx(0.81, abs=0.001)

    def test_no_confidence_returns_none(self):
        trades = [_make_trade(i, pnl=1.0, confidence=0.0) for i in range(5)]
        for t in trades:
            t.confidence = None
        m = MetricsCollector(_make_result(trades))
        assert m.brier_score() is None

    def test_empty_trades(self):
        m = MetricsCollector(_make_result([]))
        assert m.brier_score() is None

    def test_mixed_outcomes(self):
        # 5 wins at 0.8 confidence, 5 losses at 0.8 confidence
        wins = [_make_trade(i, pnl=1.0, confidence=0.80) for i in range(5)]
        losses = [_make_trade(i + 5, pnl=-1.0, confidence=0.80) for i in range(5)]
        m = MetricsCollector(_make_result(wins + losses))
        bs = m.brier_score()
        # 5 * (0.8-1)^2 + 5 * (0.8-0)^2 = 5*0.04 + 5*0.64 = 0.2 + 3.2 = 3.4 / 10 = 0.34
        assert bs == pytest.approx(0.34, abs=0.001)


class TestLogLoss:
    def test_correct_predictions_low_loss(self):
        trades = [_make_trade(i, pnl=1.0, confidence=0.95) for i in range(20)]
        m = MetricsCollector(_make_result(trades))
        ll = m.log_loss()
        assert ll is not None
        assert ll < 0.2  # Low log loss for correct high-confidence predictions

    def test_wrong_predictions_high_loss(self):
        trades = [_make_trade(i, pnl=-1.0, confidence=0.95) for i in range(20)]
        m = MetricsCollector(_make_result(trades))
        ll = m.log_loss()
        assert ll is not None
        assert ll > 2.0  # High log loss for wrong high-confidence predictions


class TestCalibrationTable:
    def test_bucket_assignment(self):
        trades = (
            [_make_trade(i, pnl=1.0, confidence=0.75) for i in range(10)] +
            [_make_trade(i + 10, pnl=-1.0, confidence=0.85) for i in range(5)]
        )
        m = MetricsCollector(_make_result(trades))
        table = m.calibration_table()
        assert "70-80" in table
        assert "80-90" in table
        assert table["70-80"]["count"] == 10
        assert table["80-90"]["count"] == 5

    def test_actual_win_rate(self):
        # 7 wins, 3 losses at 75% confidence
        wins = [_make_trade(i, pnl=1.0, confidence=0.75) for i in range(7)]
        losses = [_make_trade(i + 7, pnl=-1.0, confidence=0.75) for i in range(3)]
        m = MetricsCollector(_make_result(wins + losses))
        table = m.calibration_table()
        assert "70-80" in table
        assert table["70-80"]["actual_win_rate"] == pytest.approx(0.7, abs=0.01)
        assert table["70-80"]["predicted_win_rate"] == 0.75
        assert table["70-80"]["calibration_error"] == pytest.approx(0.05, abs=0.01)

    def test_empty_buckets_excluded(self):
        trades = [_make_trade(i, pnl=1.0, confidence=0.55) for i in range(5)]
        m = MetricsCollector(_make_result(trades))
        table = m.calibration_table()
        assert "50-60" in table
        assert "70-80" not in table  # No trades in 70-80 bucket


class TestSharpeRatio:
    def test_no_data_returns_none(self):
        m = MetricsCollector(_make_result([]))
        assert m.sharpe_ratio() is None

    def test_insufficient_days_returns_none(self):
        # Need at least 10 daily returns
        trades = [_make_trade(i, pnl=1.0) for i in range(3)]
        m = MetricsCollector(_make_result(trades))
        assert m.sharpe_ratio() is None

    def test_positive_return_positive_sharpe(self):
        # Build equity curve with consistent gains
        equity = [
            EquityPoint(
                timestamp=_ts(i),
                portfolio_value=1000 + i * 2.0,  # +0.2% daily
                cash=800.0, positions_value=200.0, open_trades=0,
            )
            for i in range(30)
        ]
        result = BacktestResult("test", _ts(0), _ts(30), 1000.0, [], equity)
        m = MetricsCollector(result)
        sharpe = m.sharpe_ratio()
        assert sharpe is not None
        assert sharpe > 0


class TestMaxDrawdown:
    def test_no_drawdown(self):
        equity = [
            EquityPoint(timestamp=_ts(i), portfolio_value=1000 + i * 10,
                        cash=800.0, positions_value=200.0, open_trades=0)
            for i in range(10)
        ]
        result = BacktestResult("test", _ts(0), _ts(10), 1000.0, [], equity)
        m = MetricsCollector(result)
        assert m.max_drawdown() == pytest.approx(0.0, abs=0.001)

    def test_50pct_drawdown(self):
        values = [1000, 900, 800, 700, 600, 500, 600, 700, 800, 900]
        equity = [
            EquityPoint(timestamp=_ts(i), portfolio_value=v,
                        cash=v, positions_value=0.0, open_trades=0)
            for i, v in enumerate(values)
        ]
        result = BacktestResult("test", _ts(0), _ts(10), 1000.0, [], equity)
        m = MetricsCollector(result)
        # Peak 1000, trough 500 = 50% drawdown
        assert m.max_drawdown() == pytest.approx(0.50, abs=0.01)


class TestBootstrapCI:
    def test_identical_distributions_not_significant(self):
        pnls = [1.0, -1.0, 0.5, -0.5] * 25  # 100 trades
        result = _bootstrap_pnl_ci(pnls, pnls, n_bootstrap=500)
        assert result["significant"] is False

    def test_clearly_different_distributions_significant(self):
        pnls_a = [-1.0] * 100  # Always lose
        pnls_b = [1.0] * 100   # Always win
        result = _bootstrap_pnl_ci(pnls_a, pnls_b, n_bootstrap=500)
        assert result["significant"] is True
        assert result["observed_diff_per_trade"] == pytest.approx(2.0)
