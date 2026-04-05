"""Phase 1: Historical data collector for backtesting.

Fetches resolved markets and price history from Polymarket APIs.
- Gamma API  : https://gamma-api.polymarket.com  (market metadata)
- CLOB API   : https://clob.polymarket.com       (price time-series)

Rate limit: 100 req/min — throttled to 1 req/sec conservatively.

Usage:
    python -m bot.backtest.cli collect --days 90
"""

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from bot.backtest.database import (
    count_markets,
    count_price_points,
    get_connection,
    init_db,
    insert_price_points,
    upsert_market,
)

logger = logging.getLogger(__name__)

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"

# Conservative throttle: 1 request per second (well under 100/min)
REQUEST_DELAY = 1.0
MAX_RETRIES = 3
RETRY_BACKOFF = 5.0

# Price history fidelity: 1440 min = daily, 60 = hourly
PRICE_FIDELITY = 60


class RateLimiter:
    def __init__(self, delay: float = REQUEST_DELAY):
        self._delay = delay
        self._last = 0.0

    async def wait(self) -> None:
        elapsed = time.monotonic() - self._last
        remaining = self._delay - elapsed
        if remaining > 0:
            await asyncio.sleep(remaining)
        self._last = time.monotonic()


class Collector:
    def __init__(self, days: int = 90, max_markets: int = 1000):
        self.days = days
        self.max_markets = max_markets
        self._limiter = RateLimiter()
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": "polymarket-warroom-backtest/1.0"},
        )
        return self

    async def __aexit__(self, *_):
        if self._client:
            await self._client.aclose()

    async def _get(self, url: str, params: dict = None) -> Optional[dict | list]:
        """GET with retry + rate limiting."""
        for attempt in range(MAX_RETRIES):
            await self._limiter.wait()
            try:
                resp = await self._client.get(url, params=params)
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    wait = RETRY_BACKOFF * (attempt + 1)
                    logger.warning(f"Rate limited, waiting {wait}s")
                    await asyncio.sleep(wait)
                elif e.response.status_code >= 500:
                    logger.warning(f"Server error {e.response.status_code}, retry {attempt+1}")
                    await asyncio.sleep(RETRY_BACKOFF)
                else:
                    logger.error(f"HTTP {e.response.status_code} for {url}")
                    return None
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                logger.warning(f"Network error ({e}), retry {attempt+1}")
                await asyncio.sleep(RETRY_BACKOFF)
            except Exception as e:
                logger.error(f"Unexpected error for {url}: {e}")
                return None
        logger.error(f"All retries failed for {url}")
        return None

    async def fetch_resolved_markets(self) -> list[dict]:
        """Fetch resolved markets from Gamma API with pagination."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.days)
        cutoff_str = cutoff.strftime("%Y-%m-%d")

        markets = []
        offset = 0
        page_size = 100

        logger.info(f"Fetching resolved markets since {cutoff_str}...")

        while len(markets) < self.max_markets:
            data = await self._get(
                f"{GAMMA_BASE}/markets",
                params={
                    "closed": "true",
                    "limit": page_size,
                    "offset": offset,
                    "order": "endDate",
                    "ascending": "false",
                },
            )

            if not data or not isinstance(data, list):
                break

            if not data:
                break

            batch_added = 0
            for raw in data:
                market = self._parse_market(raw)
                if market is None:
                    continue

                # Stop if market resolved before our cutoff
                if market["resolution_date"] and market["resolution_date"] < cutoff_str:
                    logger.info(f"Reached cutoff at offset {offset}, stopping pagination")
                    return markets

                markets.append(market)
                batch_added += 1

            logger.info(f"  Fetched {len(markets)} markets (offset={offset})")

            if len(data) < page_size:
                break

            offset += page_size

        logger.info(f"Total markets fetched: {len(markets)}")
        return markets

    def _parse_market(self, raw: dict) -> Optional[dict]:
        """Parse a raw Gamma API market dict into our schema."""
        market_id = raw.get("id") or raw.get("conditionId")
        if not market_id:
            return None

        question = raw.get("question", "").strip()
        if not question:
            return None

        # Category from tags or category field
        category = raw.get("category", "")
        if not category:
            tags = raw.get("tags") or []
            if tags and isinstance(tags[0], dict):
                category = tags[0].get("label", "")
            elif tags and isinstance(tags[0], str):
                category = tags[0]

        # Resolution date
        end_date = raw.get("endDate") or raw.get("endDateIso") or ""
        resolution_date = end_date[:10] if end_date else ""

        # Outcome from tokens (winner field)
        outcome = None
        tokens = raw.get("tokens") or []
        clob_token_yes = None
        clob_token_no = None

        for token in tokens:
            token_outcome = token.get("outcome", "").upper()
            token_id = token.get("token_id") or token.get("tokenId", "")

            if token_outcome in ("YES", "Y"):
                clob_token_yes = token_id
                if token.get("winner"):
                    outcome = "YES"
                elif token.get("price") is not None:
                    if float(token.get("price", 0)) >= 0.99:
                        outcome = "YES"
            elif token_outcome in ("NO", "N"):
                clob_token_no = token_id
                if token.get("winner"):
                    outcome = "NO"
                elif token.get("price") is not None:
                    if float(token.get("price", 0)) >= 0.99:
                        outcome = "NO"

        # Also check outcomePrices array format
        if outcome is None:
            outcome_prices = raw.get("outcomePrices")
            outcomes = raw.get("outcomes")
            if outcome_prices and outcomes:
                try:
                    prices = [float(p) for p in outcome_prices]
                    for i, p in enumerate(prices):
                        if p >= 0.99 and i < len(outcomes):
                            outcome = outcomes[i].upper()
                            break
                except (ValueError, TypeError):
                    pass

        # Skip markets with unknown outcome (not yet resolved or no data)
        if outcome is None:
            return None

        return {
            "market_id": market_id,
            "question": question[:500],
            "category": category[:100],
            "outcome": outcome,
            "resolution_date": resolution_date,
            "volume": float(raw.get("volume", 0) or 0),
            "liquidity": float(raw.get("liquidity", 0) or 0),
            "clob_token_yes": clob_token_yes,
            "clob_token_no": clob_token_no,
            "fetched_at": datetime.utcnow().isoformat(),
        }

    async def fetch_price_history(
        self, clob_token_id: str, fidelity: int = PRICE_FIDELITY
    ) -> list[dict]:
        """Fetch price history for a YES token from CLOB API."""
        data = await self._get(
            f"{CLOB_BASE}/prices-history",
            params={
                "market": clob_token_id,
                "interval": "max",
                "fidelity": fidelity,
            },
        )

        if not data or "history" not in data:
            return []

        points = []
        history = data["history"]
        for i, pt in enumerate(history):
            ts = pt.get("t") or pt.get("timestamp")
            price = pt.get("p") or pt.get("price")
            if ts is None or price is None:
                continue
            try:
                yes_price = float(price)
                # Clamp to valid range
                yes_price = max(0.0, min(1.0, yes_price))
                no_price = round(1.0 - yes_price, 6)

                # Estimate spread from adjacent prices (rough)
                spread = 0.02  # default 2%

                timestamp = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()

                points.append({
                    "timestamp": timestamp,
                    "yes_price": yes_price,
                    "no_price": no_price,
                    "volume_24h": 0,
                    "spread": spread,
                    "liquidity": 0,
                })
            except (ValueError, TypeError, OSError):
                continue

        return points

    async def run(self) -> dict:
        """Full collection pipeline. Returns summary dict."""
        init_db()
        conn = get_connection()

        markets = await self.fetch_resolved_markets()
        if not markets:
            logger.error("No markets fetched — check network / API availability")
            return {"markets": 0, "price_points": 0, "errors": 0}

        stored_markets = 0
        stored_points = 0
        errors = 0
        skipped_no_token = 0

        for i, market in enumerate(markets, 1):
            try:
                upsert_market(conn, market)
                conn.commit()
                stored_markets += 1
            except sqlite3.Error as e:
                logger.warning(f"DB error storing market {market['market_id']}: {e}")
                errors += 1
                continue

            # Fetch price history if we have a YES token
            token_id = market.get("clob_token_yes")
            if not token_id:
                skipped_no_token += 1
                if i % 50 == 0:
                    logger.info(f"  Progress: {i}/{len(markets)} markets processed")
                continue

            history = await self.fetch_price_history(token_id)
            if history:
                n = insert_price_points(conn, market["market_id"], history)
                conn.commit()
                stored_points += n

            if i % 25 == 0 or i == len(markets):
                logger.info(
                    f"  [{i}/{len(markets)}] {market['question'][:60]}... "
                    f"({len(history)} price points)"
                )

        conn.close()

        summary = {
            "markets_fetched": len(markets),
            "markets_stored": stored_markets,
            "price_points_stored": stored_points,
            "skipped_no_token": skipped_no_token,
            "errors": errors,
        }
        return summary


async def import_live_trades() -> int:
    """Import our existing live trade history into the backtest DB.

    Reads from the live warroom.db and copies closed trades to backtest.db.
    """
    import os
    live_db = os.path.join(
        os.path.dirname(__file__), "..", "..", "warroom.db"
    )
    if not os.path.exists(live_db):
        logger.warning(f"Live DB not found at {live_db}")
        return 0

    init_db()

    live_conn = sqlite3.connect(live_db)
    live_conn.row_factory = sqlite3.Row
    backtest_conn = get_connection()

    rows = live_conn.execute("""
        SELECT id, market_id, direction, entry_price, exit_price,
               opened_at, closed_at, position_size, confidence, pnl, strategy
        FROM trades
        WHERE status IN ('CLOSED', 'STOPPED_OUT')
        ORDER BY closed_at DESC
    """).fetchall()

    imported = 0
    for row in rows:
        # Determine outcome: pnl > 0 = win, <=0 = loss
        pnl = row["pnl"] or 0.0
        outcome = "WIN" if pnl > 0 else "LOSS"

        try:
            backtest_conn.execute("""
                INSERT OR REPLACE INTO our_trades
                    (trade_id, market_id, direction, entry_price, exit_price,
                     entry_time, exit_time, position_size, confidence, pnl,
                     outcome, strategy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                row["id"], row["market_id"], row["direction"],
                row["entry_price"], row["exit_price"],
                row["opened_at"], row["closed_at"],
                row["position_size"], row["confidence"],
                pnl, outcome, row["strategy"] or "",
            ))
            imported += 1
        except sqlite3.Error as e:
            logger.warning(f"Error importing trade {row['id']}: {e}")

    backtest_conn.commit()
    live_conn.close()
    backtest_conn.close()

    logger.info(f"Imported {imported} live trades into backtest DB")
    return imported
