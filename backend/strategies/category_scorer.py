"""Category scorer — tracks historical win rate per strategy/category.

Blocks trades in categories (or strategies) with <40% win rate over last 30 trades.
Uses SQLite trade history; allows all categories when insufficient data (<10 trades).
"""

import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select

from backend.config import settings
from backend.db.database import TradeRow, async_session

logger = logging.getLogger(__name__)


@dataclass
class CategoryStats:
    category: str
    count: int
    win_rate: float
    allowed: bool
    reason: str


class CategoryScorer:
    """Pre-filters trade signals by historical category/strategy performance."""

    async def is_allowed(self, category: str, lookback: int = 30) -> CategoryStats:
        """Return whether this category is allowed based on recent win rate.

        Allows if:
          - Fewer than 10 trades (insufficient data)
          - Win rate >= settings.min_category_win_rate (default 0.40)
        """
        min_wr = getattr(settings, "min_category_win_rate", 0.40)

        try:
            stats = await self._get_stats(category, lookback)
        except Exception as e:
            logger.warning(f"CategoryScorer: DB error for {category}: {e}")
            return CategoryStats(category, 0, 0.0, True, "db_error→allowed")

        if stats["count"] < 10:
            return CategoryStats(
                category, stats["count"], stats["win_rate"],
                True, f"insufficient_data ({stats['count']}<10)→allowed"
            )

        allowed = stats["win_rate"] >= min_wr
        reason = (
            f"win_rate={stats['win_rate']:.0%} >= {min_wr:.0%}→allowed"
            if allowed
            else f"win_rate={stats['win_rate']:.0%} < {min_wr:.0%}→blocked"
        )
        return CategoryStats(category, stats["count"], stats["win_rate"], allowed, reason)

    async def _get_stats(self, category: str, lookback: int) -> dict:
        """Fetch recent win/loss stats for a category key.

        Uses `strategy` column as the grouping key since `category` isn't stored on trades.
        If category matches 'llm_*' or a known strategy name, filters by that.
        Otherwise matches all trades (global stats).
        """
        async with async_session() as session:
            q = (
                select(TradeRow.pnl)
                .where(TradeRow.status.in_(["CLOSED", "STOPPED_OUT"]))
                .order_by(TradeRow.closed_at.desc())
                .limit(lookback)
            )
            # If category looks like a strategy name, filter by it
            if category and category not in ("", "all", "global"):
                q = q.where(TradeRow.strategy == category)

            result = await session.execute(q)
            pnls = [row[0] or 0.0 for row in result.all()]

        count = len(pnls)
        win_rate = sum(1 for p in pnls if p > 0) / count if count > 0 else 0.0
        return {"count": count, "win_rate": win_rate}
