"""Whale Tracker — smart money signals from Polymarket's top traders.

Adapted from dylanpersonguy/Fully-Autonomous-Polymarket-AI-Trading-Bot.

Pipeline (7 phases):
  1. Fetch top 50 traders from Polymarket leaderboard (by profit)
  2. For each whale, fetch their current market positions
  3. Score whale tier: Legendary / Elite / Pro / Rising
  4. Aggregate net direction per market_id
  5. Return WhaleSignal with direction, conviction, count

Cached for whale_refresh_minutes (default 30).
Enable with WHALE_TRACKING_ENABLED=true in .env
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import httpx

from backend.config import settings

logger = logging.getLogger(__name__)

_LEADERBOARD_URL = "https://data-api.polymarket.com/profits"
_POSITIONS_URL = "https://data-api.polymarket.com/positions"


@dataclass
class WhaleSignal:
    market_id: str
    direction: str              # "YES" or "NO"
    conviction_score: float     # 0–1, weighted by tier
    whale_count: int
    legendary_count: int = 0
    elite_count: int = 0


@dataclass
class WhaleProfile:
    address: str
    profit: float
    win_rate: float
    tier: str                   # "Legendary" | "Elite" | "Pro" | "Rising"
    tier_weight: float          # Legendary=4, Elite=3, Pro=2, Rising=1

    @staticmethod
    def from_api(data: dict) -> "WhaleProfile":
        profit = float(data.get("profit", 0) or 0)
        win_rate = float(data.get("percentPositive", 0) or 0) / 100
        address = data.get("pseudonym") or data.get("proxyWalletAddress", "")

        if profit > 100_000 and win_rate > 0.60:
            tier, weight = "Legendary", 4.0
        elif profit > 25_000 and win_rate > 0.55:
            tier, weight = "Elite", 3.0
        elif profit > 5_000 and win_rate > 0.50:
            tier, weight = "Pro", 2.0
        else:
            tier, weight = "Rising", 1.0

        return WhaleProfile(address=address, profit=profit, win_rate=win_rate, tier=tier, tier_weight=weight)


class WhaleTracker:
    """Tracks top Polymarket traders and surfaces smart money signals."""

    def __init__(self):
        self._signals: dict[str, WhaleSignal] = {}
        self._last_refresh: Optional[datetime] = None
        self._lock = asyncio.Lock()

    def get_signal(self, market_id: str) -> Optional[WhaleSignal]:
        """Return cached whale signal for a market, or None."""
        return self._signals.get(market_id)

    async def refresh(self):
        """Full 7-phase refresh. Called on a timer."""
        if not getattr(settings, "whale_tracking_enabled", False):
            return

        async with self._lock:
            try:
                await self._run_pipeline()
                self._last_refresh = datetime.utcnow()
                logger.info(
                    f"WhaleTracker: refreshed — {len(self._signals)} market signals "
                    f"from whale positions"
                )
            except Exception as e:
                logger.error(f"WhaleTracker refresh failed: {e}")

    async def _run_pipeline(self):
        async with httpx.AsyncClient(timeout=30) as client:
            # Phase 1: fetch leaderboard
            whales = await self._fetch_leaderboard(client)
            if not whales:
                logger.warning("WhaleTracker: leaderboard returned no wallets")
                return

            # Phase 2-3: fetch positions for each whale (parallel, cap at top 20)
            top_whales = whales[:20]
            position_tasks = [self._fetch_positions(client, w) for w in top_whales]
            all_positions = await asyncio.gather(*position_tasks, return_exceptions=True)

        # Phase 4-5: aggregate per market
        market_votes: dict[str, list[tuple[str, float]]] = {}  # market_id → [(direction, weight)]

        for whale, positions in zip(top_whales, all_positions):
            if isinstance(positions, Exception) or not positions:
                continue
            for pos in positions:
                market_id = pos.get("conditionId") or pos.get("market") or ""
                if not market_id:
                    continue
                outcome = pos.get("outcome", "").upper()
                size = float(pos.get("size", 0) or 0)
                if size < 10 or outcome not in ("YES", "NO"):
                    continue
                if market_id not in market_votes:
                    market_votes[market_id] = []
                market_votes[market_id].append((outcome, whale.tier_weight))

        # Phase 6-7: score and save
        new_signals: dict[str, WhaleSignal] = {}
        for market_id, votes in market_votes.items():
            if len(votes) < 2:
                continue

            yes_weight = sum(w for d, w in votes if d == "YES")
            no_weight = sum(w for d, w in votes if d == "NO")
            total_weight = yes_weight + no_weight

            if total_weight == 0:
                continue

            direction = "YES" if yes_weight >= no_weight else "NO"
            conviction = max(yes_weight, no_weight) / total_weight
            whale_count = len(votes)

            # Count by tier (need whale objects, but we only have weights)
            legendary = sum(1 for _, w in votes if w == 4.0)
            elite = sum(1 for _, w in votes if w == 3.0)

            new_signals[market_id] = WhaleSignal(
                market_id=market_id,
                direction=direction,
                conviction_score=round(conviction, 3),
                whale_count=whale_count,
                legendary_count=legendary,
                elite_count=elite,
            )

        self._signals = new_signals

    async def _fetch_leaderboard(self, client: httpx.AsyncClient) -> list[WhaleProfile]:
        limit = 50
        try:
            resp = await client.get(_LEADERBOARD_URL, params={"limit": limit, "offset": 0})
            resp.raise_for_status()
            data = resp.json()
            # API returns list directly or wrapped in "data"
            rows = data if isinstance(data, list) else data.get("data", [])
            return [WhaleProfile.from_api(r) for r in rows if r.get("proxyWalletAddress") or r.get("pseudonym")]
        except Exception as e:
            logger.warning(f"WhaleTracker: leaderboard fetch error: {e}")
            return []

    async def _fetch_positions(self, client: httpx.AsyncClient, whale: WhaleProfile) -> list[dict]:
        try:
            resp = await client.get(_POSITIONS_URL, params={"user": whale.address, "limit": 100})
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else data.get("data", [])
        except Exception:
            return []


# Singleton
whale_tracker = WhaleTracker()
