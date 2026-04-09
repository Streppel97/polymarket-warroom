"""Session memory — injects historical trading context into LLM prompts at startup.

Reads:
  1. Last 7 days of data/daily/*/metrics.json → Brier trend, worst buckets
  2. Recent 50 closed trades from SQLite → best/worst categories by win rate
  3. Ruflo memory namespace 'trade_patterns' → stored cross-session summaries

Produces a SessionContext string injected into LLM_SCANNER_SYSTEM.
"""

import glob
import json
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select

from backend.db.database import TradeRow, async_session

logger = logging.getLogger(__name__)

_DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data", "daily")


@dataclass
class SessionContext:
    brier_rolling: Optional[float] = None
    brier_trend: str = "unknown"          # "improving" | "stable" | "degrading" | "unknown"
    best_categories: list[str] = field(default_factory=list)
    worst_buckets: list[str] = field(default_factory=list)
    recent_patterns: str = ""

    def to_prompt_text(self) -> str:
        """Format context as a compact text block for LLM injection."""
        lines = ["=== SESSION MEMORY ==="]

        if self.brier_rolling is not None:
            lines.append(f"Brier score (rolling): {self.brier_rolling:.3f} — trend: {self.brier_trend}")
        if self.worst_buckets:
            lines.append(f"Overconfident buckets (calibration error >0.15): {', '.join(self.worst_buckets)}")
        if self.best_categories:
            lines.append(f"Best categories (highest win rate, ≥10 trades): {', '.join(self.best_categories)}")
        if self.recent_patterns:
            lines.append(f"Recent patterns: {self.recent_patterns}")

        lines.append("=== END SESSION MEMORY ===")
        return "\n".join(lines)


class SessionMemory:
    """Loads and stores trading session context for cross-session learning."""

    def __init__(self):
        self._context: Optional[SessionContext] = None

    @property
    def context(self) -> Optional[SessionContext]:
        return self._context

    async def load(self) -> SessionContext:
        """Load context from metrics files + DB + Ruflo. Called at startup."""
        ctx = SessionContext()

        try:
            ctx.brier_rolling, ctx.brier_trend = self._load_brier_trend()
        except Exception as e:
            logger.warning(f"SessionMemory: failed to load Brier trend: {e}")

        try:
            ctx.worst_buckets = self._load_worst_buckets()
        except Exception as e:
            logger.warning(f"SessionMemory: failed to load bucket data: {e}")

        try:
            ctx.best_categories = await self._load_best_categories()
        except Exception as e:
            logger.warning(f"SessionMemory: failed to load category stats: {e}")

        try:
            ctx.recent_patterns = await self._load_ruflo_patterns()
        except Exception as e:
            logger.debug(f"SessionMemory: Ruflo patterns unavailable: {e}")

        self._context = ctx
        logger.info(
            f"SessionMemory loaded: brier={ctx.brier_rolling}, trend={ctx.brier_trend}, "
            f"best_cats={ctx.best_categories}, worst_buckets={ctx.worst_buckets}"
        )
        return ctx

    def _load_brier_trend(self) -> tuple[Optional[float], str]:
        """Return (rolling_brier, trend) from last 7 days of metrics files."""
        pattern = os.path.join(_DATA_DIR, "*", "metrics.json")
        files = sorted(glob.glob(pattern))[-7:]  # last 7 days

        scores = []
        for path in files:
            try:
                with open(path) as f:
                    data = json.load(f)
                b = (
                    data.get("overall", {}).get("brier_score_rolling_200")
                    or data.get("overall", {}).get("brier_score_today")
                    or data.get("brier_score")
                )
                if b is not None:
                    scores.append(float(b))
            except Exception:
                continue

        if not scores:
            return None, "unknown"

        rolling = scores[-1]

        if len(scores) >= 3:
            first_half = sum(scores[: len(scores) // 2]) / (len(scores) // 2)
            second_half = sum(scores[len(scores) // 2 :]) / (len(scores) - len(scores) // 2)
            delta = second_half - first_half
            if delta < -0.01:
                trend = "improving"
            elif delta > 0.01:
                trend = "degrading"
            else:
                trend = "stable"
        else:
            trend = "stable"

        return rolling, trend

    def _load_worst_buckets(self) -> list[str]:
        """Return confidence buckets with calibration error > 0.15 from latest metrics."""
        pattern = os.path.join(_DATA_DIR, "*", "metrics.json")
        files = sorted(glob.glob(pattern))
        if not files:
            return []

        try:
            with open(files[-1]) as f:
                data = json.load(f)
        except Exception:
            return []

        buckets = data.get("confidence_buckets") or data.get("calibration_buckets") or {}
        bad = []
        for bucket_label, stats in buckets.items():
            err = stats.get("calibration_error", 0)
            if err is not None and abs(float(err)) > 0.15:
                bad.append(f"{bucket_label}% (error={err:.2f})")
        return bad

    async def _load_best_categories(self, lookback: int = 50) -> list[str]:
        """Return top 3 categories by win rate from recent closed trades (min 10 trades)."""
        try:
            async with async_session() as session:
                result = await session.execute(
                    select(TradeRow.strategy, TradeRow.pnl)
                    .where(TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]))
                    .order_by(TradeRow.closed_at.desc())
                    .limit(lookback)
                )
                rows = result.all()
        except Exception:
            return []

        # Group by strategy (best proxy for category when category not stored on trade)
        from collections import defaultdict
        stats: dict[str, list[float]] = defaultdict(list)
        for strategy, pnl in rows:
            if strategy:
                stats[strategy].append(pnl or 0.0)

        ranked = []
        for strat, pnls in stats.items():
            if len(pnls) >= 5:
                wr = sum(1 for p in pnls if p > 0) / len(pnls)
                ranked.append((strat, wr, len(pnls)))

        ranked.sort(key=lambda x: x[1], reverse=True)
        return [f"{s} ({wr:.0%} WR, n={n})" for s, wr, n in ranked[:3]]

    async def _load_ruflo_patterns(self) -> str:
        """Load stored trade pattern summaries using semantic similarity search.

        Uses sentence-transformers (installed via simplemem dep) to find the
        most relevant past patterns — not just the 3 most recent.
        Falls back to date-ordered if sentence-transformers unavailable.
        """
        patterns_dir = os.path.join(os.path.dirname(__file__), "..", "..", "data", "patterns")
        pattern_files = sorted(glob.glob(os.path.join(patterns_dir, "*.json")))
        if not pattern_files:
            return ""

        summaries = []
        for path in pattern_files[-30:]:  # load up to last 30 days
            try:
                with open(path) as f:
                    data = json.load(f)
                summary = data.get("summary", "")
                if summary:
                    summaries.append((os.path.basename(path).replace(".json", ""), summary))
            except Exception:
                continue

        if not summaries:
            return ""

        # Try semantic search with sentence-transformers
        try:
            from sentence_transformers import SentenceTransformer, util
            model = SentenceTransformer("all-MiniLM-L6-v2")
            query = "calibration issues, best strategies, trading patterns, brier score"
            texts = [s for _, s in summaries]
            embeddings = model.encode(texts + [query], convert_to_tensor=True)
            scores = util.cos_sim(embeddings[-1], embeddings[:-1])[0]
            top_idx = scores.argsort(descending=True)[:3].tolist()
            results = [f"{summaries[i][0]}: {summaries[i][1]}" for i in top_idx]
            logger.debug(f"SessionMemory: semantic search found {len(results)} relevant patterns")
            return " | ".join(results)
        except Exception:
            # Fallback: return 3 most recent
            recent = summaries[-3:]
            return " | ".join(f"{d}: {s}" for d, s in recent)

    async def store_daily_patterns(self, report: dict):
        """Store today's pattern summary to data/patterns/YYYY-MM-DD.json for next session."""
        today = datetime.utcnow().strftime("%Y-%m-%d")
        patterns_dir = os.path.join(os.path.dirname(__file__), "..", "..", "data", "patterns")
        os.makedirs(patterns_dir, exist_ok=True)

        overall = report.get("overall", {})
        wr = overall.get("win_rate", 0)
        pnl = overall.get("total_pnl", 0)
        brier = overall.get("brier_score_today") or overall.get("brier_score_rolling_200")
        n = overall.get("total_trades_today") or report.get("total_trades_today", 0)

        summary = (
            f"{n} trades, WR={wr:.0%}, P&L=${pnl:+.2f}, "
            f"Brier={brier:.3f}" if brier else f"{n} trades, WR={wr:.0%}, P&L=${pnl:+.2f}"
        )

        out = {
            "date": today,
            "summary": summary,
            "best_categories": report.get("category_breakdown", {}),
        }

        path = os.path.join(patterns_dir, f"{today}.json")
        with open(path, "w") as f:
            json.dump(out, f, indent=2)

        logger.info(f"SessionMemory: stored daily pattern for {today}: {summary}")


# Singleton
session_memory = SessionMemory()
