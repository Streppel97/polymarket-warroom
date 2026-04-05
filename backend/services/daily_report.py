"""Daily trade report — comprehensive analysis with 4 JSON exports.

Exports to reports/daily/{YYYY-MM-DD}/:
1. positions.json — current open positions snapshot
2. trade_history.json — all trades closed today
3. pnl_summary.json — P&L, Brier, log loss, Sortino, calibration buckets
4. market_snapshot.json — all tracked markets with current data
"""

import json
import logging
import math
import os
from datetime import datetime, timedelta
from statistics import mean, stdev

from sqlalchemy import select

from backend.db.database import TradeRow, MarketRow, PriceHistoryRow, async_session

logger = logging.getLogger(__name__)

REPORTS_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "reports")


async def generate_daily_report(target_date: datetime | None = None) -> dict:
    """Generate full daily report with all metrics from research recommendations."""
    if target_date is None:
        target_date = datetime.utcnow()

    day_start = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    date_str = day_start.date().isoformat()

    try:
        async with async_session() as session:
            # Closed trades today
            result = await session.execute(
                select(TradeRow).where(
                    TradeRow.closed_at >= day_start,
                    TradeRow.closed_at < day_end,
                    TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                ).order_by(TradeRow.closed_at)
            )
            trades = list(result.scalars())

            # Open trades (for positions export)
            open_result = await session.execute(
                select(TradeRow).where(TradeRow.status == "OPEN")
            )
            open_trades = list(open_result.scalars())

            # Market categories
            all_market_ids = list({t.market_id for t in trades + open_trades})
            category_map = {}
            if all_market_ids:
                market_result = await session.execute(
                    select(MarketRow).where(MarketRow.id.in_(all_market_ids))
                )
                for m in market_result.scalars():
                    category_map[m.id] = m.category or "unknown"

            # All recent trades for rolling metrics
            rolling_result = await session.execute(
                select(TradeRow).where(
                    TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                ).order_by(TradeRow.closed_at.desc()).limit(100)
            )
            rolling_trades = list(rolling_result.scalars())

            # Active markets for snapshot
            markets_result = await session.execute(
                select(MarketRow).where(MarketRow.active == True).limit(200)
            )
            active_markets = list(markets_result.scalars())

    except Exception as e:
        logger.error(f"Daily report query failed: {e}")
        return {"error": str(e), "date": date_str}

    # Build the report
    report = _build_pnl_summary(trades, rolling_trades, category_map, date_str)

    # Export all 4 JSON files
    _export_positions(open_trades, category_map, date_str)
    _export_trade_history(trades, category_map, date_str)
    _export_pnl_summary(report, date_str)
    _export_market_snapshot(active_markets, date_str)

    # Also save the combined report (backward compatible)
    _save_report_json(report, date_str)

    return report


def _build_pnl_summary(
    trades: list, rolling_trades: list, category_map: dict, date_str: str
) -> dict:
    """Build the comprehensive P&L summary with all research-recommended metrics."""
    if not trades:
        return {
            "date": date_str,
            "summary": "No trades closed today.",
            "total_trades": 0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "strategy_breakdown": {},
            "category_breakdown": {},
            "timing_analysis": {},
            "calibration_data": [],
            "calibration_buckets": {},
            "brier_score": None,
            "log_loss": None,
            "sortino_ratio": None,
            "avg_edge_captured": None,
            "max_drawdown_today": None,
            "capital_utilization": None,
            "worst_trades": [],
            "best_trades": [],
            "recommendations": ["No data yet — keep running the system."],
        }

    pnls = [t.pnl or 0.0 for t in trades]
    wins = [t for t in trades if (t.pnl or 0) > 0]
    losses = [t for t in trades if (t.pnl or 0) <= 0]
    total_pnl = sum(pnls)
    win_rate = len(wins) / len(trades)

    # --- Strategy breakdown ---
    strategy_stats: dict[str, dict] = {}
    for t in trades:
        strat = t.strategy or "unknown"
        if strat not in strategy_stats:
            strategy_stats[strat] = {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0, "pnls": []}
        strategy_stats[strat]["trades"] += 1
        strategy_stats[strat]["pnl"] += t.pnl or 0.0
        strategy_stats[strat]["pnls"].append(t.pnl or 0.0)
        if (t.pnl or 0) > 0:
            strategy_stats[strat]["wins"] += 1
        else:
            strategy_stats[strat]["losses"] += 1

    strategy_summary = {}
    for strat, s in strategy_stats.items():
        avg = mean(s["pnls"]) if s["pnls"] else 0.0
        std = stdev(s["pnls"]) if len(s["pnls"]) > 1 else 0.0
        strategy_summary[strat] = {
            "trades": s["trades"],
            "win_rate": round(s["wins"] / s["trades"], 3),
            "total_pnl": round(s["pnl"], 2),
            "avg_pnl": round(avg, 2),
            "std_pnl": round(std, 2),
        }

    # --- Category breakdown ---
    category_stats: dict[str, dict] = {}
    for t in trades:
        cat = category_map.get(t.market_id, "unknown")
        if cat not in category_stats:
            category_stats[cat] = {"trades": 0, "wins": 0, "pnl": 0.0}
        category_stats[cat]["trades"] += 1
        category_stats[cat]["pnl"] += t.pnl or 0.0
        if (t.pnl or 0) > 0:
            category_stats[cat]["wins"] += 1

    category_summary = {}
    for cat, s in category_stats.items():
        category_summary[cat] = {
            "trades": s["trades"],
            "win_rate": round(s["wins"] / s["trades"], 3) if s["trades"] > 0 else 0.0,
            "total_pnl": round(s["pnl"], 2),
        }

    # --- Calibration data, Brier score, and Log loss ---
    calibration_data = []
    for t in trades:
        if t.confidence is not None:
            outcome = 1.0 if (t.pnl or 0) > 0 else 0.0
            calibration_data.append({
                "confidence": round(t.confidence, 3),
                "outcome": outcome,
                "squared_error": round((t.confidence - outcome) ** 2, 4),
            })

    brier_score = None
    log_loss_val = None
    if len(calibration_data) >= 5:
        brier_score = round(mean(d["squared_error"] for d in calibration_data), 4)

        # Log loss: -mean(o*log(p) + (1-o)*log(1-p))
        log_losses = []
        for d in calibration_data:
            p = max(0.01, min(0.99, d["confidence"]))
            o = d["outcome"]
            ll = -(o * math.log(p) + (1 - o) * math.log(1 - p))
            log_losses.append(ll)
        log_loss_val = round(mean(log_losses), 4)

    # --- Calibration buckets (research: bin into 50-60%, 60-70%, etc.) ---
    calibration_buckets = {}
    if calibration_data:
        buckets = [(0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0)]
        for low, high in buckets:
            bucket_data = [d for d in calibration_data if low <= d["confidence"] < high]
            if bucket_data:
                predicted_mid = (low + high) / 2
                actual_wr = mean(d["outcome"] for d in bucket_data)
                calibration_buckets[f"{int(low*100)}-{int(high*100)}%"] = {
                    "count": len(bucket_data),
                    "predicted_midpoint": round(predicted_mid, 2),
                    "actual_win_rate": round(actual_wr, 3),
                    "calibration_error": round(actual_wr - predicted_mid, 3),
                }

    # --- Sortino ratio (downside deviation only, better for binary markets) ---
    sortino_ratio = None
    if len(pnls) >= 5:
        avg_return = mean(pnls)
        negative_returns = [p for p in pnls if p < 0]
        if negative_returns:
            downside_dev = (mean(r ** 2 for r in negative_returns)) ** 0.5
            if downside_dev > 0:
                sortino_ratio = round(avg_return / downside_dev, 3)

    # --- Average edge captured (for wins) ---
    avg_edge_captured = None
    edges = []
    for t in wins:
        if t.entry_price and t.exit_price and t.entry_price > 0:
            edge = (t.exit_price - t.entry_price) / t.entry_price
            edges.append(edge)
    if edges:
        avg_edge_captured = round(mean(edges), 4)

    # --- Max drawdown today ---
    max_drawdown_today = None
    if pnls:
        cumulative = 0.0
        peak = 0.0
        worst_dd = 0.0
        for p in pnls:
            cumulative += p
            if cumulative > peak:
                peak = cumulative
            dd = cumulative - peak
            if dd < worst_dd:
                worst_dd = dd
        max_drawdown_today = round(worst_dd, 2)

    # --- Capital utilization ---
    capital_utilization = None
    total_sizes = [t.position_size or 0 for t in trades]
    if total_sizes:
        # Rough estimate: avg position size * avg concurrent positions / initial balance
        avg_size = mean(total_sizes)
        capital_utilization = round(avg_size * len(trades) / max(sum(total_sizes), 1), 3)

    # --- Hold duration analysis ---
    durations = []
    for t in trades:
        if t.opened_at and t.closed_at:
            dur_h = (t.closed_at - t.opened_at).total_seconds() / 3600
            durations.append(dur_h)

    timing = {}
    if durations:
        timing["avg_hold_hours"] = round(mean(durations), 2)
        timing["min_hold_hours"] = round(min(durations), 2)
        timing["max_hold_hours"] = round(max(durations), 2)

        short_trades = [(t, d) for t, d in zip(trades, durations) if d < 1]
        long_trades = [(t, d) for t, d in zip(trades, durations) if d >= 1]
        if short_trades:
            timing["short_hold_win_rate"] = round(
                sum(1 for t, _ in short_trades if (t.pnl or 0) > 0) / len(short_trades), 3
            )
        if long_trades:
            timing["long_hold_win_rate"] = round(
                sum(1 for t, _ in long_trades if (t.pnl or 0) > 0) / len(long_trades), 3
            )

    # --- Best/worst trades ---
    sorted_by_pnl = sorted(trades, key=lambda t: t.pnl or 0, reverse=True)

    def _trade_summary(t: TradeRow) -> dict:
        dur = None
        if t.opened_at and t.closed_at:
            dur = round((t.closed_at - t.opened_at).total_seconds() / 3600, 2)
        return {
            "id": t.id,
            "market": (t.question or t.market_id)[:80],
            "direction": t.direction,
            "strategy": t.strategy,
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "position_size": t.position_size,
            "pnl": round(t.pnl or 0, 2),
            "confidence": t.confidence,
            "status": t.status,
            "hold_hours": dur,
        }

    best_trades = [_trade_summary(t) for t in sorted_by_pnl[:3]]
    worst_trades = [_trade_summary(t) for t in sorted_by_pnl[-3:] if (t.pnl or 0) < 0]

    # --- Recommendations ---
    recommendations = _generate_recommendations(
        trades, strategy_summary, win_rate, total_pnl, timing, brier_score, calibration_buckets
    )

    return {
        "date": date_str,
        "generated_at": datetime.utcnow().isoformat(),
        "total_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "total_pnl": round(total_pnl, 2),
        "win_rate": round(win_rate, 3),
        "avg_pnl_per_trade": round(mean(pnls), 2),
        "best_single_trade": round(max(pnls), 2),
        "worst_single_trade": round(min(pnls), 2),
        "strategy_breakdown": strategy_summary,
        "category_breakdown": category_summary,
        "timing_analysis": timing,
        "calibration_data": calibration_data,
        "calibration_buckets": calibration_buckets,
        "brier_score": brier_score,
        "log_loss": log_loss_val,
        "sortino_ratio": sortino_ratio,
        "avg_edge_captured": avg_edge_captured,
        "max_drawdown_today": max_drawdown_today,
        "capital_utilization": capital_utilization,
        "best_trades": best_trades,
        "worst_trades": worst_trades,
        "recommendations": recommendations,
    }


def _generate_recommendations(
    trades, strategy_summary, win_rate, total_pnl, timing, brier_score, calibration_buckets
) -> list[str]:
    recs = []

    if win_rate < 0.4:
        recs.append(
            f"Win rate is {win_rate:.0%} — below 40%. "
            "Consider raising the min_ev_threshold or tightening entry conditions."
        )

    if total_pnl < 0:
        recs.append(
            "Today ended negative. Check if stop-losses triggered early "
            "or if mean-reversion entries were premature."
        )

    for strat, s in strategy_summary.items():
        if s["trades"] >= 3 and s["win_rate"] < 0.35:
            recs.append(
                f"Strategy '{strat}' had a {s['win_rate']:.0%} win rate on {s['trades']} trades "
                f"(P&L ${s['total_pnl']:+.2f}). Consider disabling or recalibrating."
            )
        if s["trades"] >= 3 and s["win_rate"] > 0.65 and s["total_pnl"] > 0:
            recs.append(
                f"Strategy '{strat}' is performing well: {s['win_rate']:.0%} win rate, "
                f"${s['total_pnl']:+.2f} P&L. Consider increasing position sizing."
            )

    short_wr = timing.get("short_hold_win_rate")
    long_wr = timing.get("long_hold_win_rate")
    if short_wr is not None and long_wr is not None:
        if short_wr < long_wr - 0.2:
            recs.append(
                f"Short holds ({short_wr:.0%}) underperform long holds ({long_wr:.0%}). "
                "Consider wider stop-losses."
            )
        elif long_wr < short_wr - 0.2:
            recs.append(
                f"Short trades ({short_wr:.0%}) outperform long ({long_wr:.0%}). "
                "Consider tighter take-profit targets."
            )

    if brier_score is not None:
        if brier_score > 0.25:
            recs.append(
                f"Brier score {brier_score:.3f} is poor (>0.25). "
                "Probability estimates need significant calibration improvement."
            )
        elif brier_score < 0.10:
            recs.append(f"Brier score {brier_score:.3f} is excellent (<0.10).")

    # Check calibration buckets for systematic bias
    for bucket, data in calibration_buckets.items():
        if data["count"] >= 5 and abs(data["calibration_error"]) > 0.15:
            direction = "overconfident" if data["calibration_error"] < 0 else "underconfident"
            recs.append(
                f"Calibration issue in {bucket} bucket: {direction} "
                f"(predicted {data['predicted_midpoint']:.0%}, actual {data['actual_win_rate']:.0%}, "
                f"n={data['count']}). Adjust LLM calibration offset."
            )

    if not recs:
        recs.append("Performance looks on track. No major adjustments needed.")

    return recs


# --- JSON export functions ---

def _ensure_export_dir(date_str: str) -> str:
    """Create reports/daily/YYYY-MM-DD/ directory."""
    export_dir = os.path.join(REPORTS_DIR, "daily", date_str)
    os.makedirs(export_dir, exist_ok=True)
    return export_dir


def _export_positions(open_trades: list, category_map: dict, date_str: str):
    """Export current open positions snapshot."""
    export_dir = _ensure_export_dir(date_str)
    positions = []
    for t in open_trades:
        positions.append({
            "market_id": t.market_id,
            "question": (t.question or "")[:200],
            "category": category_map.get(t.market_id, "unknown"),
            "direction": t.direction,
            "entry_price": t.entry_price,
            "position_size_usd": t.position_size,
            "confidence": t.confidence,
            "strategy": t.strategy,
            "stop_loss": t.stop_loss,
            "target_price": t.target_price,
            "entry_time": t.opened_at.isoformat() if t.opened_at else None,
        })
    _write_json(os.path.join(export_dir, "positions.json"), positions)


def _export_trade_history(trades: list, category_map: dict, date_str: str):
    """Export all trades closed today with full detail."""
    export_dir = _ensure_export_dir(date_str)
    history = []
    for t in trades:
        hold_hours = None
        if t.opened_at and t.closed_at:
            hold_hours = round((t.closed_at - t.opened_at).total_seconds() / 3600, 2)

        exit_reason = "resolution_win" if (t.pnl or 0) > 0 else "resolution_loss"
        if t.status == "STOPPED_OUT":
            exit_reason = "stop_loss"

        brier = None
        log_loss = None
        if t.confidence is not None:
            outcome = 1.0 if (t.pnl or 0) > 0 else 0.0
            brier = round((t.confidence - outcome) ** 2, 4)
            p = max(0.01, min(0.99, t.confidence))
            log_loss = round(-(outcome * math.log(p) + (1 - outcome) * math.log(1 - p)), 4)

        history.append({
            "id": t.id,
            "market_id": t.market_id,
            "question": (t.question or "")[:200],
            "category": category_map.get(t.market_id, "unknown"),
            "direction": t.direction,
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "position_size_usd": t.position_size,
            "confidence": t.confidence,
            "realized_pnl": round(t.pnl or 0, 4),
            "strategy": t.strategy,
            "exit_reason": exit_reason,
            "hold_time_hours": hold_hours,
            "brier_score": brier,
            "log_loss": log_loss,
            "opened_at": t.opened_at.isoformat() if t.opened_at else None,
            "closed_at": t.closed_at.isoformat() if t.closed_at else None,
        })
    _write_json(os.path.join(export_dir, "trade_history.json"), history)


def _export_pnl_summary(report: dict, date_str: str):
    """Export the full P&L summary report."""
    export_dir = _ensure_export_dir(date_str)
    _write_json(os.path.join(export_dir, "pnl_summary.json"), report)


def _export_market_snapshot(active_markets: list, date_str: str):
    """Export snapshot of all active markets."""
    export_dir = _ensure_export_dir(date_str)
    snapshot = []
    for m in active_markets:
        snapshot.append({
            "id": m.id,
            "question": (m.question or "")[:200],
            "category": m.category,
            "yes_price": m.outcome_yes_price,
            "no_price": m.outcome_no_price,
            "volume_24h": m.volume_24h,
            "liquidity": m.liquidity,
            "spread": m.spread,
            "resolution_date": m.resolution_date.isoformat() if m.resolution_date else None,
            "last_updated": m.last_updated.isoformat() if m.last_updated else None,
        })
    _write_json(os.path.join(export_dir, "market_snapshot.json"), snapshot)


def _save_report_json(report: dict, date_str: str):
    """Save combined report (backward compatible with original format)."""
    try:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        filepath = os.path.join(REPORTS_DIR, f"daily_{date_str}.json")
        _write_json(filepath, report)
        logger.info(f"Daily report saved to {filepath}")
    except Exception as e:
        logger.error(f"Failed to save daily report: {e}")


def _write_json(filepath: str, data):
    """Write JSON file with error handling."""
    try:
        with open(filepath, "w") as f:
            json.dump(data, f, indent=2, default=str)
    except Exception as e:
        logger.error(f"Failed to write {filepath}: {e}")
