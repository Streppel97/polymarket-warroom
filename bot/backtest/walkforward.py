"""Phase 6: Walk-forward validation.

Prevents overfitting by testing strategy parameters on out-of-sample data.

Methodology:
- Split data into rolling windows: N days in-sample, M days out-of-sample
- Optimize (or just evaluate) on in-sample window
- Test on out-of-sample window (no lookahead)
- Slide window forward by M days and repeat
- Report: in-sample vs out-of-sample performance ratio (WFA efficiency)
- Flag strategies where out-of-sample performance drops >50% vs in-sample (overfit signal)

Usage:
    python -m bot.backtest.cli walkforward --strategy edge_only --is-days 60 --oos-days 20
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from bot.backtest.engine import BacktestEngine
from bot.backtest.metrics import MetricsCollector
from bot.backtest.models import BacktestResult
from bot.backtest.strategies import BaseBacktestStrategy

logger = logging.getLogger(__name__)


@dataclass
class WFAWindow:
    window_id: int
    is_start: datetime
    is_end: datetime
    oos_start: datetime
    oos_end: datetime
    is_result: Optional[BacktestResult] = None
    oos_result: Optional[BacktestResult] = None


@dataclass
class WFAReport:
    strategy_name: str
    is_days: int
    oos_days: int
    windows: list[WFAWindow] = field(default_factory=list)

    def efficiency(self) -> Optional[float]:
        """WFA efficiency = avg(OOS ROI) / avg(IS ROI). >0.5 = good."""
        is_rois = []
        oos_rois = []
        for w in self.windows:
            if w.is_result and w.oos_result:
                is_rois.append(MetricsCollector(w.is_result).roi())
                oos_rois.append(MetricsCollector(w.oos_result).roi())
        if not is_rois or not oos_rois:
            return None
        avg_is = sum(is_rois) / len(is_rois)
        avg_oos = sum(oos_rois) / len(oos_rois)
        if avg_is == 0:
            return None
        return avg_oos / avg_is

    def is_overfit(self, threshold: float = 0.50) -> bool:
        """Returns True if OOS performance dropped >threshold vs IS."""
        eff = self.efficiency()
        if eff is None:
            return False
        return eff < threshold

    def summary(self) -> str:
        lines = [
            f"Walk-Forward Analysis — {self.strategy_name}",
            f"IS: {self.is_days}d / OOS: {self.oos_days}d",
            f"Windows: {len(self.windows)}",
            f"",
            f"{'Win':>4}  {'IS ROI':>8}  {'OOS ROI':>8}  {'IS WR':>7}  {'OOS WR':>7}  {'Overfit?':>8}",
            f"{'─'*4}  {'─'*8}  {'─'*8}  {'─'*7}  {'─'*7}  {'─'*8}",
        ]
        for w in self.windows:
            if not w.is_result or not w.oos_result:
                continue
            is_m = MetricsCollector(w.is_result)
            oos_m = MetricsCollector(w.oos_result)
            is_roi = is_m.roi()
            oos_roi = oos_m.roi()
            is_wr = is_m.win_rate()
            oos_wr = oos_m.win_rate()
            ratio = oos_roi / is_roi if is_roi != 0 else 0
            overfit = "YES" if ratio < 0.5 else "no"
            lines.append(
                f"{w.window_id:4d}  "
                f"{is_roi*100:+7.1f}%  "
                f"{oos_roi*100:+7.1f}%  "
                f"{is_wr:6.1%}  "
                f"{oos_wr:6.1%}  "
                f"{overfit:>8}"
            )

        eff = self.efficiency()
        lines += [
            f"",
            f"WFA Efficiency: {eff:.2f}" if eff is not None else "WFA Efficiency: N/A",
            f"Overfit: {self.is_overfit()}",
            (
                "WARNING: Strategy may be overfit — out-of-sample performance "
                "drops >50% vs in-sample."
            ) if self.is_overfit() else
            "OK: Strategy generalizes reasonably to out-of-sample data.",
        ]
        return "\n".join(lines)


class WalkForwardValidator:
    """Runs walk-forward validation on a strategy factory."""

    def __init__(
        self,
        strategy_factory,
        is_days: int = 60,
        oos_days: int = 20,
        initial_capital: float = 1000.0,
        max_position_pct: float = 0.05,
        max_entry_price: float = 0.75,
        taker_fee: float = 0.0002,
        gas_cost: float = 0.007,
    ):
        self.strategy_factory = strategy_factory
        self.is_days = is_days
        self.oos_days = oos_days
        self.initial_capital = initial_capital
        self.max_position_pct = max_position_pct
        self.max_entry_price = max_entry_price
        self.taker_fee = taker_fee
        self.gas_cost = gas_cost

    def _make_windows(
        self, data_start: datetime, data_end: datetime
    ) -> list[WFAWindow]:
        windows = []
        i = 0
        cursor = data_start
        while True:
            is_start = cursor
            is_end = is_start + timedelta(days=self.is_days)
            oos_start = is_end
            oos_end = oos_start + timedelta(days=self.oos_days)

            if oos_end > data_end:
                break

            windows.append(WFAWindow(
                window_id=i + 1,
                is_start=is_start,
                is_end=is_end,
                oos_start=oos_start,
                oos_end=oos_end,
            ))
            i += 1
            cursor = oos_start  # Slide forward by OOS period

        return windows

    def _run_window(
        self,
        strategy: BaseBacktestStrategy,
        start: datetime,
        end: datetime,
    ) -> Optional[BacktestResult]:
        """Run a single backtest window."""
        try:
            engine = BacktestEngine(
                strategy=strategy,
                initial_capital=self.initial_capital,
                max_position_pct=self.max_position_pct,
                max_entry_price=self.max_entry_price,
                taker_fee=self.taker_fee,
                gas_cost=self.gas_cost,
                start_date=start,
                end_date=end,
            )
            return engine.run()
        except Exception as e:
            logger.error(f"WFA window {start}→{end} failed: {e}")
            return None

    def run(self, data_start: datetime, data_end: datetime) -> WFAReport:
        """Execute full walk-forward analysis."""
        strategy_instance = self.strategy_factory()
        report = WFAReport(
            strategy_name=strategy_instance.name,
            is_days=self.is_days,
            oos_days=self.oos_days,
        )

        windows = self._make_windows(data_start, data_end)
        logger.info(
            f"WFA: {len(windows)} windows, "
            f"IS={self.is_days}d OOS={self.oos_days}d"
        )

        for window in windows:
            logger.info(
                f"  Window {window.window_id}: "
                f"IS {window.is_start.date()}→{window.is_end.date()}, "
                f"OOS {window.oos_start.date()}→{window.oos_end.date()}"
            )

            # In-sample run
            is_strategy = self.strategy_factory()
            window.is_result = self._run_window(
                is_strategy, window.is_start, window.is_end
            )

            # Out-of-sample run (fresh strategy instance — no IS state leakage)
            oos_strategy = self.strategy_factory()
            window.oos_result = self._run_window(
                oos_strategy, window.oos_start, window.oos_end
            )

            report.windows.append(window)

        return report
