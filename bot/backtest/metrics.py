"""Phase 3: Metrics calculator for backtest results.

All metrics are computed from a list of BacktestTrade + EquityPoint objects.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from typing import Optional

from bot.backtest.models import BacktestResult, BacktestTrade, EquityPoint


BUCKET_LABELS = ["50-60", "60-70", "70-80", "80-90", "90-100"]
BUCKET_MIDPOINTS = {
    "00-50": 0.25, "50-60": 0.55, "60-70": 0.65,
    "70-80": 0.75, "80-90": 0.85, "90-100": 0.95,
}


def _conf_bucket(confidence: float) -> str:
    if confidence < 0.5:
        return "00-50"
    elif confidence < 0.6:
        return "50-60"
    elif confidence < 0.7:
        return "60-70"
    elif confidence < 0.8:
        return "70-80"
    elif confidence < 0.9:
        return "80-90"
    else:
        return "90-100"


class MetricsCollector:
    """Calculates all performance metrics from a backtest result."""

    def __init__(self, result: BacktestResult):
        self.result = result
        self.trades = [t for t in result.trades if t.pnl is not None]
        self.equity = result.equity_curve

    # ------------------------------------------------------------------
    # Core metrics
    # ------------------------------------------------------------------

    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        wins = sum(1 for t in self.trades if (t.pnl or 0) > 0)
        return wins / len(self.trades)

    def total_pnl(self) -> float:
        return sum(t.pnl or 0 for t in self.trades)

    def roi(self) -> float:
        if self.result.initial_capital <= 0:
            return 0.0
        return self.total_pnl() / self.result.initial_capital

    def profit_factor(self) -> Optional[float]:
        gross_wins = sum(t.pnl for t in self.trades if (t.pnl or 0) > 0)
        gross_losses = abs(sum(t.pnl for t in self.trades if (t.pnl or 0) <= 0))
        if gross_losses == 0:
            return None
        return gross_wins / gross_losses

    def avg_win(self) -> float:
        wins = [t.pnl for t in self.trades if (t.pnl or 0) > 0]
        return sum(wins) / len(wins) if wins else 0.0

    def avg_loss(self) -> float:
        losses = [abs(t.pnl) for t in self.trades if (t.pnl or 0) <= 0]
        return sum(losses) / len(losses) if losses else 0.0

    def win_loss_ratio(self) -> Optional[float]:
        al = self.avg_loss()
        if al == 0:
            return None
        return self.avg_win() / al

    def expectancy(self) -> float:
        wr = self.win_rate()
        return wr * self.avg_win() - (1 - wr) * self.avg_loss()

    # ------------------------------------------------------------------
    # Calibration metrics
    # ------------------------------------------------------------------

    def brier_score(self) -> Optional[float]:
        """Mean squared error between predicted probability and outcome."""
        scored = [t for t in self.trades if t.confidence is not None]
        if not scored:
            return None
        errors = []
        for t in scored:
            outcome = 1.0 if (t.pnl or 0) > 0 else 0.0
            errors.append((t.confidence - outcome) ** 2)
        return sum(errors) / len(errors)

    def log_loss(self) -> Optional[float]:
        """Log loss with clipping to prevent infinity."""
        scored = [t for t in self.trades if t.confidence is not None]
        if not scored:
            return None
        losses = []
        for t in scored:
            p = max(0.01, min(0.99, t.confidence))
            outcome = 1.0 if (t.pnl or 0) > 0 else 0.0
            losses.append(-(outcome * math.log(p) + (1 - outcome) * math.log(1 - p)))
        return sum(losses) / len(losses)

    def calibration_table(self) -> dict:
        """Per-bucket: predicted vs actual win rate, count, P&L, calibration error."""
        buckets: dict[str, list[BacktestTrade]] = defaultdict(list)
        for t in self.trades:
            label = _conf_bucket(t.confidence or 0.5)
            buckets[label].append(t)

        table = {}
        for label in ["00-50", "50-60", "60-70", "70-80", "80-90", "90-100"]:
            group = buckets.get(label, [])
            if not group:
                continue
            wins = [t for t in group if (t.pnl or 0) > 0]
            actual_wr = len(wins) / len(group)
            predicted_wr = BUCKET_MIDPOINTS.get(label, 0.5)
            total_pnl = sum(t.pnl or 0 for t in group)
            table[label] = {
                "count": len(group),
                "actual_win_rate": round(actual_wr, 4),
                "predicted_win_rate": predicted_wr,
                "calibration_error": round(abs(predicted_wr - actual_wr), 4),
                "total_pnl": round(total_pnl, 4),
                "avg_pnl": round(total_pnl / len(group), 4),
            }
        return table

    # ------------------------------------------------------------------
    # Risk-adjusted metrics
    # ------------------------------------------------------------------

    def daily_returns(self) -> list[float]:
        """Returns list of daily portfolio returns."""
        if len(self.equity) < 2:
            return []

        by_day: dict[str, float] = {}
        for pt in self.equity:
            day = pt.timestamp.strftime("%Y-%m-%d")
            by_day[day] = pt.portfolio_value

        days = sorted(by_day.keys())
        returns = []
        for i in range(1, len(days)):
            prev = by_day[days[i - 1]]
            curr = by_day[days[i]]
            if prev > 0:
                returns.append((curr - prev) / prev)
        return returns

    def sharpe_ratio(self, risk_free: float = 0.0) -> Optional[float]:
        rets = self.daily_returns()
        if len(rets) < 10:
            return None
        mean_r = sum(rets) / len(rets)
        std_r = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / len(rets))
        if std_r == 0:
            return None
        return (mean_r - risk_free / 365) / std_r * math.sqrt(365)

    def sortino_ratio(self, risk_free: float = 0.0) -> Optional[float]:
        rets = self.daily_returns()
        if len(rets) < 10:
            return None
        mean_r = sum(rets) / len(rets)
        downside = [r for r in rets if r < 0]
        if not downside:
            return None
        downside_std = math.sqrt(sum(r ** 2 for r in downside) / len(downside))
        if downside_std == 0:
            return None
        return (mean_r - risk_free / 365) / downside_std * math.sqrt(365)

    def max_drawdown(self) -> float:
        if len(self.equity) < 2:
            return 0.0
        peak = self.equity[0].portfolio_value
        max_dd = 0.0
        for pt in self.equity:
            if pt.portfolio_value > peak:
                peak = pt.portfolio_value
            dd = (peak - pt.portfolio_value) / peak if peak > 0 else 0
            max_dd = max(max_dd, dd)
        return max_dd

    # ------------------------------------------------------------------
    # Full summary
    # ------------------------------------------------------------------

    def full_metrics(self) -> dict:
        """Return all metrics as a dict."""
        return {
            "strategy": self.result.strategy_name,
            "period": {
                "start": self.result.start_date.isoformat() if self.result.start_date else None,
                "end": self.result.end_date.isoformat() if self.result.end_date else None,
            },
            "trades": {
                "total": len(self.trades),
                "wins": sum(1 for t in self.trades if (t.pnl or 0) > 0),
                "losses": sum(1 for t in self.trades if (t.pnl or 0) <= 0),
            },
            "performance": {
                "total_pnl": round(self.total_pnl(), 4),
                "roi_pct": round(self.roi() * 100, 2),
                "win_rate": round(self.win_rate(), 4),
                "profit_factor": round(self.profit_factor(), 3) if self.profit_factor() else None,
                "avg_win": round(self.avg_win(), 4),
                "avg_loss": round(self.avg_loss(), 4),
                "win_loss_ratio": round(self.win_loss_ratio(), 3) if self.win_loss_ratio() else None,
                "expectancy": round(self.expectancy(), 4),
            },
            "risk": {
                "max_drawdown_pct": round(self.max_drawdown() * 100, 2),
                "sharpe_ratio": round(self.sharpe_ratio(), 3) if self.sharpe_ratio() else None,
                "sortino_ratio": round(self.sortino_ratio(), 3) if self.sortino_ratio() else None,
            },
            "calibration": {
                "brier_score": round(self.brier_score(), 4) if self.brier_score() else None,
                "log_loss": round(self.log_loss(), 4) if self.log_loss() else None,
                "brier_target": 0.15,
                "brier_status": self._brier_status(),
                "buckets": self.calibration_table(),
            },
            "initial_capital": self.result.initial_capital,
            "final_capital": self.equity[-1].portfolio_value if self.equity else self.result.initial_capital,
        }

    def _brier_status(self) -> str:
        bs = self.brier_score()
        if bs is None:
            return "INSUFFICIENT_DATA"
        if bs < 0.15:
            return "GOOD"
        if bs > 0.25:
            return "POOR"
        return "ACCEPTABLE"

    def summary_line(self) -> str:
        """One-line summary for printing."""
        m = self.full_metrics()
        p = m["performance"]
        r = m["risk"]
        c = m["calibration"]
        return (
            f"{self.result.strategy_name:30s} | "
            f"Trades={m['trades']['total']:4d} | "
            f"WR={p['win_rate']:.0%} | "
            f"P&L=${p['total_pnl']:+.2f} | "
            f"ROI={p['roi_pct']:+.1f}% | "
            f"PF={p['profit_factor'] or 'N/A'} | "
            f"MDD={r['max_drawdown_pct']:.1f}% | "
            f"Brier={c['brier_score'] or 'N/A'}"
        )


def compare_results(a: BacktestResult, b: BacktestResult) -> dict:
    """Compare two backtest results side by side."""
    ma = MetricsCollector(a).full_metrics()
    mb = MetricsCollector(b).full_metrics()

    def delta(key_path: list[str]) -> Optional[float]:
        va = ma
        vb = mb
        for k in key_path:
            va = va.get(k) if va else None
            vb = vb.get(k) if vb else None
        if va is None or vb is None:
            return None
        try:
            return round(float(vb) - float(va), 4)
        except (TypeError, ValueError):
            return None

    def pct_delta(key_path: list[str]) -> Optional[float]:
        va = ma
        vb = mb
        for k in key_path:
            va = va.get(k) if va else None
            vb = vb.get(k) if vb else None
        if va is None or vb is None or va == 0:
            return None
        try:
            return round((float(vb) - float(va)) / abs(float(va)) * 100, 1)
        except (TypeError, ValueError):
            return None

    comparison = {
        "strategy_a": a.strategy_name,
        "strategy_b": b.strategy_name,
        "metrics_a": ma,
        "metrics_b": mb,
        "deltas": {
            "total_pnl": delta(["performance", "total_pnl"]),
            "win_rate": delta(["performance", "win_rate"]),
            "profit_factor": delta(["performance", "profit_factor"]),
            "roi_pct": delta(["performance", "roi_pct"]),
            "max_drawdown_pct": delta(["risk", "max_drawdown_pct"]),
            "sharpe_ratio": delta(["risk", "sharpe_ratio"]),
            "brier_score": delta(["calibration", "brier_score"]),
            "trades_total": delta(["trades", "total"]),
        },
    }

    # Bootstrapped P&L confidence interval (if 100+ trades each)
    ta = [t.pnl for t in a.trades if t.pnl is not None]
    tb = [t.pnl for t in b.trades if t.pnl is not None]
    if len(ta) >= 100 and len(tb) >= 100:
        comparison["statistical_significance"] = _bootstrap_pnl_ci(ta, tb)

    return comparison


def _bootstrap_pnl_ci(
    pnls_a: list[float],
    pnls_b: list[float],
    n_bootstrap: int = 1000,
    ci: float = 0.95,
) -> dict:
    """Bootstrap confidence interval on mean P&L difference (B - A)."""
    import random
    rng = random.Random(42)

    mean_a = sum(pnls_a) / len(pnls_a)
    mean_b = sum(pnls_b) / len(pnls_b)
    observed_diff = mean_b - mean_a

    diffs = []
    na, nb = len(pnls_a), len(pnls_b)
    for _ in range(n_bootstrap):
        sample_a = [rng.choice(pnls_a) for _ in range(na)]
        sample_b = [rng.choice(pnls_b) for _ in range(nb)]
        diffs.append(sum(sample_b) / nb - sum(sample_a) / na)

    diffs.sort()
    lower_idx = int((1 - ci) / 2 * n_bootstrap)
    upper_idx = int((1 + ci) / 2 * n_bootstrap)
    ci_lower = diffs[lower_idx]
    ci_upper = diffs[upper_idx]

    # Significant if CI doesn't cross zero
    significant = (ci_lower > 0) or (ci_upper < 0)

    return {
        "observed_diff_per_trade": round(observed_diff, 4),
        f"ci_{int(ci*100)}_lower": round(ci_lower, 4),
        f"ci_{int(ci*100)}_upper": round(ci_upper, 4),
        "significant": significant,
        "n_bootstrap": n_bootstrap,
        "note": (
            "Difference is statistically significant" if significant
            else "Difference may be noise — not statistically significant"
        ),
    }
