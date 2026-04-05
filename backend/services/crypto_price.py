"""Crypto spot price cache — fetches BTC/ETH/SOL from Binance public API."""

import asyncio
import logging
import time
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

BINANCE_URL = "https://api.binance.com/api/v3/ticker/price"

SYMBOL_MAP = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
}


class CryptoPriceCache:
    """Fetches and caches crypto spot prices from Binance. Thread-safe read, async write."""

    def __init__(self, ttl_seconds: float = 30.0):
        self._prices: dict[str, float] = {}
        self._last_refresh: float = 0.0
        self._ttl = ttl_seconds

    def get(self, symbol: str) -> Optional[float]:
        """Synchronous read — safe to call from strategy evaluate()."""
        return self._prices.get(symbol.upper())

    def all_prices(self) -> dict[str, float]:
        return dict(self._prices)

    async def refresh(self):
        """Fetch all tracked symbols from Binance and update cache."""
        async with httpx.AsyncClient(timeout=10.0) as client:
            for symbol, pair in SYMBOL_MAP.items():
                try:
                    resp = await client.get(BINANCE_URL, params={"symbol": pair})
                    resp.raise_for_status()
                    price = float(resp.json()["price"])
                    self._prices[symbol] = price
                except Exception as e:
                    logger.warning(f"Failed to fetch {pair}: {e}")

        self._last_refresh = time.monotonic()

        if self._prices:
            summary = "  ".join(
                f"{sym}=${price:,.2f}" for sym, price in self._prices.items()
            )
            logger.info(f"[crypto_price] {summary}")


# Module-level singleton — imported by strategy and main.py
crypto_price_cache = CryptoPriceCache()
