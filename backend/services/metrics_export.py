"""Daily metrics export — confidence bucket feedback loop.

Writes data/daily/{YYYY-MM-DD}/metrics.json with:
- Per-bucket: count, win rate, avg entry price, total P&L, avg P&L/trade
- Overall: Brier score, profit factor, avg win, avg loss, win/loss ratio
- Calibration error per bucket (predicted vs actual win rate)

This is the primary feedback loop to track whether calibration fixes are working.
"""

import json
import logging
import math
import os
from datetime import datetime, timedelta

from sqlalchemy import select

from backend.db.database import TradeRow, async_session

logger = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data")


def _bucket_label(confidence: float | None) -> str:
    if confidence is None:
        return "unknown"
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


def _bucket_midpoint(label: str) -> float | None:
    """Return the predicted win rate midpoint for a confidence bucket."""
    midpoints = {
        "00-50": 0.25,
        "50-60": 0.55,
        "60-70": 0.65,
        "70-80": 0.75,
        "80-90": 0.85,
        "90-100": 0.95,
    }
    return midpoints.get(label)


def _brier_score(trades: list) -> float | None:
    """Mean squared error between predicted probability and binary outcome."""
    scored = [
        t for t in trades
        if t.confidence is not None and t.pnl is not None
    ]
    if not scored:
        return None
    errors = []
    for t in scored:
        outcome = 1.0 if t.pnl > 0 else 0.0
        errors.append((t.confidence - outcome) ** 2)
    return round(sum(errors) / len(errors), 4)


async def export_daily_metrics(target_date: datetime | None = None) -> dict:
    """Build and write metrics.json for the given date. Returns the metrics dict."""
    if target_date is None:
        target_date = datetime.utcnow()

    day_start = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    date_str = day_start.date().isoformat()

    try:
        async with async_session() as session:
            # Today's closed trades
            result = await session.execute(
                select(TradeRow).where(
                    TradeRow.closed_at >= day_start,
                    TradeRow.closed_at < day_end,
                    TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                ).order_by(TradeRow.closed_at)
            )
            trades = list(result.scalars())

            # All-time closed trades for rolling Brier
            all_result = await session.execute(
                select(TradeRow).where(
                    TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]),
                ).order_by(TradeRow.closed_at.desc()).limit(200)
            )
            all_trades = list(all_result.scalars())

    except Exception as e:
        logger.error(f"Metrics export query failed: {e}")
        return {}

    # --- Overall metrics ---
    wins = [t for t in trades if (t.pnl or 0) > 0]
    losses = [t for t in trades if (t.pnl or 0) <= 0]
    total_pnl = sum(t.pnl or 0 for t in trades)
    gross_wins = sum(t.pnl for t in wins) if wins else 0.0
    gross_losses = abs(sum(t.pnl for t in losses)) if losses else 0.0
    profit_factor = round(gross_wins / gross_losses, 3) if gross_losses > 0 else None
    avg_win = round(gross_wins / len(wins), 4) if wins else 0.0
    avg_loss = round(gross_losses / len(losses), 4) if losses else 0.0
    win_rate = round(len(wins) / len(trades), 4) if trades else 0.0

    # --- Confidence bucket breakdown ---
    bucket_map: dict[str, list] = {}
    for t in trades:
        label = _bucket_label(t.confidence)
        bucket_map.setdefault(label, []).append(t)

    buckets = {}
    for label in ["00-50", "50-60", "60-70", "70-80", "80-90", "90-100", "unknown"]:
        group = bucket_map.get(label, [])
        if not group:
            continue

        b_wins = [t for t in group if (t.pnl or 0) > 0]
        b_losses = [t for t in group if (t.pnl or 0) <= 0]
        b_total_pnl = sum(t.pnl or 0 for t in group)
        b_win_rate = round(len(b_wins) / len(group), 4)
        b_avg_entry = round(sum(t.entry_price for t in group) / len(group), 4)
        b_avg_pnl = round(b_total_pnl / len(group), 4)

        predicted = _bucket_midpoint(label)
        cal_error = round(abs(predicted - b_win_rate), 4) if predicted is not None else None

        buckets[label] = {
            "count": len(group),
            "win_rate": b_win_rate,
            "predicted_win_rate": predicted,
            "calibration_error": cal_error,
            "avg_entry_price": b_avg_entry,
            "total_pnl": round(b_total_pnl, 4),
            "avg_pnl_per_trade": b_avg_pnl,
            "gross_wins": round(sum(t.pnl for t in b_wins), 4) if b_wins else 0.0,
            "gross_losses": round(abs(sum(t.pnl for t in b_losses)), 4) if b_losses else 0.0,
        }

    # --- Calibration quality ---
    brier_today = _brier_score(trades)
    brier_rolling = _brier_score(all_trades)

    # Worst calibration bucket (highest error with >= 5 trades)
    worst_bucket = None
    worst_error = 0.0
    for label, b in buckets.items():
        err = b.get("calibration_error") or 0.0
        if b["count"] >= 5 and err > worst_error:
            worst_error = err
            worst_bucket = label

    metrics = {
        "date": date_str,
        "generated_at": datetime.utcnow().isoformat(),
        "total_trades_today": len(trades),
        "overall": {
            "win_rate": win_rate,
            "total_pnl": round(total_pnl, 4),
            "gross_wins": round(gross_wins, 4),
            "gross_losses": round(gross_losses, 4),
            "profit_factor": profit_factor,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "win_loss_ratio": round(avg_win / avg_loss, 3) if avg_loss > 0 else None,
            "brier_score_today": brier_today,
            "brier_score_rolling_200": brier_rolling,
            "brier_target": 0.15,
            "brier_status": (
                "GOOD" if brier_rolling and brier_rolling < 0.15
                else "POOR" if brier_rolling and brier_rolling > 0.25
                else "ACCEPTABLE" if brier_rolling
                else "INSUFFICIENT_DATA"
            ),
        },
        "confidence_buckets": buckets,
        "calibration_summary": {
            "worst_bucket": worst_bucket,
            "worst_calibration_error": round(worst_error, 4) if worst_error else None,
            "use_confidence_sizing_recommended": (
                brier_rolling is not None and brier_rolling < 0.15
            ),
        },
    }

    _write_metrics(metrics, date_str)
    return metrics


def _write_metrics(metrics: dict, date_str: str):
    """Write metrics to data/daily/{date}/metrics.json."""
    try:
        out_dir = os.path.join(DATA_DIR, "daily", date_str)
        os.makedirs(out_dir, exist_ok=True)
        filepath = os.path.join(out_dir, "metrics.json")
        with open(filepath, "w") as f:
            json.dump(metrics, f, indent=2, default=str)
        logger.info(f"Metrics written to {filepath}")
    except Exception as e:
        logger.error(f"Failed to write metrics: {e}")
