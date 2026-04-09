"""Market Scanner Agent — polls all Polymarket markets and flags opportunities."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from backend.config import settings
from backend.db.database import PriceHistoryRow, async_session
from backend.models.market import Market, MarketSignal
from backend.services.polymarket_client import PolymarketClient
from backend.services.whale_tracker import whale_tracker

logger = logging.getLogger(__name__)

_CRYPTO_KEYWORDS = re.compile(
    r"\b(BTC|Bitcoin|ETH|Ethereum|SOL|Solana)\b", re.IGNORECASE
)


class ScannerAgent:
    """Continuously scans active Polymarket markets for trading opportunities."""

    def __init__(self, client: PolymarketClient):
        self.client = client
        self._running = False
        self._last_scan: Optional[datetime] = None
        self._scan_count = 0
        self._signals: list[MarketSignal] = []
        self._price_history: dict[str, list[tuple[datetime, float]]] = {}
        self._callbacks: list = []

    def on_signals(self, callback):
        """Register callback for new signals."""
        self._callbacks.append(callback)

    @property
    def latest_signals(self) -> list[MarketSignal]:
        return self._signals.copy()

    @property
    def scan_count(self) -> int:
        return self._scan_count

    @property
    def last_scan_time(self) -> Optional[datetime]:
        return self._last_scan

    async def initialize(self):
        """Load price history from DB into memory so strategies work immediately after restart."""
        since = datetime.utcnow() - timedelta(hours=48)
        try:
            async with async_session() as session:
                result = await session.execute(
                    select(PriceHistoryRow)
                    .where(PriceHistoryRow.timestamp >= since)
                    .order_by(PriceHistoryRow.timestamp)
                )
                rows = list(result.scalars())

            for row in rows:
                if row.market_id not in self._price_history:
                    self._price_history[row.market_id] = []
                self._price_history[row.market_id].append((row.timestamp, row.price_yes))

            total_points = sum(len(v) for v in self._price_history.values())
            logger.info(
                f"Loaded {total_points} price history points for "
                f"{len(self._price_history)} markets from DB"
            )
        except Exception as e:
            logger.error(f"Failed to load price history: {e}")

    async def scan_once(self) -> list[MarketSignal]:
        """Run a single scan of all markets."""
        logger.info("Starting market scan...")
        try:
            markets = await self.client.get_all_markets(active=True)
        except Exception as e:
            logger.error(f"Failed to fetch markets: {e}")
            return []

        self._scan_count += 1
        self._last_scan = datetime.utcnow()

        # Filter and score
        signals = []
        for market in markets:
            if not self._passes_filters(market):
                continue

            signal = self._evaluate_market(market)
            if signal and signal.signal_strength > 0.1:
                signals.append(signal)

            # Track price history
            self._record_price(market)

        # Sort by signal strength descending
        signals.sort(key=lambda s: s.signal_strength, reverse=True)
        self._signals = signals[:settings.scanner_signal_limit]

        logger.info(
            f"Scan #{self._scan_count}: {len(markets)} markets scanned, "
            f"{len(self._signals)} signals generated"
        )

        # Store price history in DB (only markets that passed filters)
        filtered_markets = [m for m in markets if self._passes_filters(m)]
        await self._persist_price_history(filtered_markets)

        # Notify callbacks
        for cb in self._callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(self._signals)
                else:
                    cb(self._signals)
            except Exception as e:
                logger.error(f"Signal callback error: {e}")

        return self._signals

    async def start(self, interval: Optional[int] = None):
        """Start continuous scanning loop."""
        interval = interval or settings.scan_interval_seconds
        self._running = True
        logger.info(f"Scanner started, interval={interval}s")

        while self._running:
            await self.scan_once()
            await asyncio.sleep(interval)

    def stop(self):
        """Stop the scanner."""
        self._running = False
        logger.info("Scanner stopped")

    def _is_crypto_deadline_market(self, market: Market) -> bool:
        """True if this is a BTC/ETH/SOL price market expiring in the scalp window."""
        if not _CRYPTO_KEYWORDS.search(market.question or ""):
            return False
        if not market.resolution_date:
            return False
        now = datetime.now(timezone.utc)
        resolution = market.resolution_date
        if resolution.tzinfo is None:
            resolution = resolution.replace(tzinfo=timezone.utc)
        minutes_left = (resolution - now).total_seconds() / 60
        return settings.deadline_scalp_min_minutes <= minutes_left <= settings.deadline_scalp_max_minutes

    def _passes_filters(self, market: Market) -> bool:
        """Check if market passes minimum filter criteria."""
        # Crypto deadline markets bypass normal filters
        if self._is_crypto_deadline_market(market):
            return True

        # Minimum liquidity
        if market.liquidity < settings.min_liquidity:
            return False

        # Minimum volume
        if market.volume_24h < settings.min_volume_24h:
            return False

        # Max spread
        if market.spread > settings.max_spread and market.spread > 0:
            return False

        # Price range (avoid near-certain outcomes)
        if market.outcome_yes_price < settings.min_price or market.outcome_yes_price > settings.max_price:
            return False

        # Time to resolution
        if market.resolution_date:
            now = datetime.now(timezone.utc)
            resolution = market.resolution_date
            if resolution.tzinfo is None:
                resolution = resolution.replace(tzinfo=timezone.utc)
            time_left = resolution - now
            if time_left < timedelta(hours=settings.min_time_to_resolution_hours):
                return False

        return True

    def _evaluate_market(self, market: Market) -> Optional[MarketSignal]:
        """Score a market and produce a signal if it looks interesting.

        Scoring components (max 1.0):
          0.25 — raw 24h volume (top-traded markets are most liquid/relevant)
          0.20 — volume/liquidity ratio (unusual activity vs pool size)
          0.20 — 1h price momentum (something is moving)
          0.15 — price near 50/50 (highest uncertainty = most edge potential)
          0.10 — tight spread (cheaper to trade)
          0.10 — deep liquidity >$100k (safer fills)
        """
        score = 0.0
        direction = "YES"
        reasons = []

        # Price momentum signals
        price_changes = self._get_price_changes(market.id)
        change_1h = price_changes.get("1h", 0.0)
        change_6h = price_changes.get("6h", 0.0)
        change_24h = price_changes.get("24h", 0.0)

        # Raw 24h volume — top markets by absolute trading activity get priority
        if market.volume_24h >= 100_000:
            score += 0.25
            reasons.append(f"High volume: ${market.volume_24h:,.0f}")
        elif market.volume_24h >= 20_000:
            score += 0.15
            reasons.append(f"Moderate volume: ${market.volume_24h:,.0f}")
        elif market.volume_24h >= 5_000:
            score += 0.05
            reasons.append(f"Low volume: ${market.volume_24h:,.0f}")

        # Volume relative to liquidity (unusual spike in activity)
        if market.liquidity > 0:
            vol_liq_ratio = market.volume_24h / market.liquidity
            if vol_liq_ratio > 2.0:
                score += 0.20
                reasons.append(f"Volume spike: {vol_liq_ratio:.1f}x liquidity")
            elif vol_liq_ratio > 0.5:
                score += 0.10
                reasons.append(f"Active volume ratio: {vol_liq_ratio:.2f}")

        # 1h price momentum — something is happening right now
        if abs(change_1h) > 0.05:
            score += 0.20
            direction = "YES" if change_1h > 0 else "NO"
            reasons.append(f"Strong 1h move: {change_1h:+.1%}")
        elif abs(change_1h) > 0.02:
            score += 0.10
            direction = "YES" if change_1h > 0 else "NO"
            reasons.append(f"1h momentum: {change_1h:+.1%}")

        # Price near 50/50 — maximum uncertainty = best edge potential
        mid_distance = abs(market.outcome_yes_price - 0.5)
        if mid_distance < 0.1:
            score += 0.15
            reasons.append("Price near 50/50")
        elif mid_distance < 0.2:
            score += 0.08
            reasons.append(f"Price at {market.outcome_yes_price:.2f}")

        # Tight spread — cheaper to enter and exit
        if market.spread < 0.01:
            score += 0.10
            reasons.append(f"Very tight spread: {market.spread:.3f}")
        elif market.spread < 0.03:
            score += 0.05
            reasons.append(f"Tight spread: {market.spread:.3f}")

        # Deep liquidity — reduces slippage risk
        if market.liquidity > 100_000:
            score += 0.10
            reasons.append(f"Deep liquidity: ${market.liquidity:,.0f}")
        elif market.liquidity > 50_000:
            score += 0.05
            reasons.append(f"Good liquidity: ${market.liquidity:,.0f}")

        # Time to resolution
        if market.resolution_date:
            now = datetime.now(timezone.utc)
            resolution = market.resolution_date
            if resolution.tzinfo is None:
                resolution = resolution.replace(tzinfo=timezone.utc)
            days_left = (resolution - now).total_seconds() / 86400
            time_to_res = resolution - now
        else:
            days_left = 30
            time_to_res = timedelta(days=30)

        # Whale signal — smart money agreement bonus
        if getattr(settings, "whale_tracking_enabled", False):
            whale = whale_tracker.get_signal(market.id)
            if whale and whale.conviction_score >= 0.60 and whale.whale_count >= 2:
                score += 0.10
                tier_note = ""
                if whale.legendary_count:
                    tier_note = f", {whale.legendary_count} legendary"
                elif whale.elite_count:
                    tier_note = f", {whale.elite_count} elite"
                reasons.append(
                    f"Whale signal: {whale.whale_count} whales→{whale.direction} "
                    f"(conviction={whale.conviction_score:.0%}{tier_note})"
                )

        score = min(score, 1.0)

        if not reasons:
            return None

        # Refine direction from momentum context
        if change_1h > 0.02:
            direction = "YES"
        elif change_1h < -0.02:
            direction = "NO"
        elif market.outcome_yes_price < 0.4:
            direction = "YES"  # underdog, more upside
        else:
            direction = "NO"

        return MarketSignal(
            market_id=market.id,
            question=market.question,
            category=market.category,
            current_price_yes=market.outcome_yes_price,
            current_price_no=market.outcome_no_price,
            volume_24h=market.volume_24h,
            liquidity=market.liquidity,
            price_change_1h=change_1h,
            price_change_6h=change_6h,
            price_change_24h=change_24h,
            spread=market.spread,
            time_to_resolution=time_to_res,
            signal_strength=score,
            signal_direction=direction,
            reasoning="; ".join(reasons),
        )

    def _record_price(self, market: Market):
        """Record price data point for history tracking."""
        if market.id not in self._price_history:
            self._price_history[market.id] = []

        self._price_history[market.id].append(
            (datetime.utcnow(), market.outcome_yes_price)
        )

        # Keep last 1000 data points per market
        if len(self._price_history[market.id]) > 1000:
            self._price_history[market.id] = self._price_history[market.id][-1000:]

    def _get_price_changes(self, market_id: str) -> dict[str, float]:
        """Calculate price changes over various time windows."""
        history = self._price_history.get(market_id, [])
        if len(history) < 2:
            return {"1h": 0.0, "6h": 0.0, "24h": 0.0}

        now = datetime.utcnow()
        current_price = history[-1][1]
        changes = {}

        for label, delta in [("1h", timedelta(hours=1)), ("6h", timedelta(hours=6)), ("24h", timedelta(hours=24))]:
            target_time = now - delta
            closest = None
            for ts, price in history:
                if ts <= target_time:
                    closest = price
            if closest is not None and closest > 0:
                changes[label] = (current_price - closest) / closest
            else:
                changes[label] = 0.0

        return changes

    async def _persist_price_history(self, markets: list[Market]):
        """Store price snapshots to database."""
        try:
            async with async_session() as session:
                for market in markets[:500]:  # Top 500 filtered markets
                    row = PriceHistoryRow(
                        market_id=market.id,
                        price_yes=market.outcome_yes_price,
                        price_no=market.outcome_no_price,
                        volume=market.volume_24h,
                        timestamp=datetime.utcnow(),
                    )
                    session.add(row)
                await session.commit()
        except Exception as e:
            logger.error(f"Failed to persist price history: {e}")
