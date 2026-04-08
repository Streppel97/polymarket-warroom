"""Deadline Scalper — trades crypto price prediction markets close to expiry."""

import logging
import math
import re
from typing import Optional

from backend.models.market import MarketSignal
from backend.models.trade import TradeDirection, TradeSignal

logger = logging.getLogger(__name__)

# Default hourly vol per symbol (fallback when no price history available)
# BTC real hourly vol is typically 1-2%; use 1.0% as conservative default
HOURLY_VOL = {
    "BTC": 0.010,
    "ETH": 0.012,
    "SOL": 0.018,
}

# Minimum price observations needed to compute dynamic vol
_MIN_VOL_OBSERVATIONS = 4

# Regex patterns
_SYMBOL_RE = re.compile(
    r"\b(BTC|Bitcoin|ETH|Ethereum|SOL|Solana)\b", re.IGNORECASE
)
_STRIKE_RE = re.compile(
    r"\$\s*([\d,]+(?:\.\d+)?)\s*[kK]?\b"
)
_ABOVE_RE = re.compile(r"\b(above|over|higher|exceed|surpass)\b", re.IGNORECASE)
_BELOW_RE = re.compile(r"\b(below|under|lower|drop|fall)\b", re.IGNORECASE)


def _normal_cdf(z: float) -> float:
    """Standard normal CDF approximation using math.erf."""
    return (1.0 + math.erf(z / math.sqrt(2.0))) / 2.0


def _parse_symbol(text: str) -> Optional[str]:
    m = _SYMBOL_RE.search(text)
    if not m:
        return None
    raw = m.group(1).upper()
    mapping = {
        "BITCOIN": "BTC",
        "ETHEREUM": "ETH",
        "SOLANA": "SOL",
    }
    return mapping.get(raw, raw)


def _parse_strike(text: str) -> Optional[float]:
    """Extract strike price from question text."""
    m = _STRIKE_RE.search(text)
    if not m:
        return None
    raw = m.group(1).replace(",", "")
    value = float(raw)
    # Handle 'k' suffix already in the surrounding match
    if re.search(r"\$\s*[\d,]+\s*[kK]\b", text):
        if value < 10000:
            value *= 1000
    return value


def _realized_hourly_vol(prices: list[float]) -> Optional[float]:
    """Compute realized hourly vol from a list of recent spot prices.

    Prices should be sampled at roughly equal intervals. Returns None if
    there are fewer than _MIN_VOL_OBSERVATIONS observations.
    """
    if len(prices) < _MIN_VOL_OBSERVATIONS:
        return None
    log_returns = [
        math.log(prices[i] / prices[i - 1])
        for i in range(1, len(prices))
        if prices[i - 1] > 0
    ]
    if not log_returns:
        return None
    n = len(log_returns)
    mean_r = sum(log_returns) / n
    variance = sum((r - mean_r) ** 2 for r in log_returns) / max(n - 1, 1)
    return math.sqrt(variance)


def _parse_direction(text: str) -> Optional[str]:
    """Returns 'YES' if market resolves YES when price is above strike, else 'NO'."""
    if _ABOVE_RE.search(text):
        return "above"
    if _BELOW_RE.search(text):
        return "below"
    return None


class DeadlineScalper:
    """
    Identifies crypto price prediction markets expiring in 5–90 minutes and
    computes edge by comparing the Polymarket implied probability to a
    log-normal fair probability based on current spot price.

    Entry signal fires only when edge > min_edge_threshold.
    """

    def __init__(
        self,
        price_cache,
        min_minutes: int = 5,
        max_minutes: int = 90,
        min_edge: float = 0.08,
    ):
        self.price_cache = price_cache
        self.min_minutes = min_minutes
        self.max_minutes = max_minutes
        self.min_edge = min_edge

    def evaluate(self, signal: MarketSignal) -> Optional[TradeSignal]:
        # 1. Time window check
        minutes_left = signal.time_to_resolution.total_seconds() / 60
        if not (self.min_minutes <= minutes_left <= self.max_minutes):
            return None

        question = signal.question or ""

        # 2. Parse symbol
        symbol = _parse_symbol(question)
        if not symbol:
            return None

        # 3. Parse strike
        strike = _parse_strike(question)
        if not strike or strike <= 0:
            return None

        # 4. Parse direction
        direction_hint = _parse_direction(question)
        if not direction_hint:
            return None

        # 5. Get spot price
        spot = self.price_cache.get(symbol)
        if not spot:
            logger.debug(f"No spot price for {symbol}, skipping {signal.market_id}")
            return None

        # 6. Fair probability (log-normal)
        # Prefer dynamic vol from recent price history; fall back to defaults
        default_vol = HOURLY_VOL.get(symbol, 0.012)
        price_history = getattr(self.price_cache, "history", {}).get(symbol)
        dynamic_vol = _realized_hourly_vol(price_history) if price_history else None
        vol = dynamic_vol if dynamic_vol is not None else default_vol
        logger.debug(
            f"[deadline_scalper] {symbol} vol={vol:.4f} "
            f"({'dynamic' if dynamic_vol is not None else 'default'})"
        )
        sigma = vol * math.sqrt(minutes_left / 60.0)
        if sigma <= 0:
            return None

        log_ratio = math.log(spot / strike)
        z = log_ratio / sigma

        # fair_prob = P(spot_at_expiry > strike)
        fair_prob_above = _normal_cdf(z)

        # 7. Determine direction and edge — always use YES price as reference
        entry_price = signal.current_price_yes
        if direction_hint == "above":
            market_implied = signal.current_price_yes
            fair = fair_prob_above
            edge = fair - market_implied
            trade_direction = TradeDirection.BUY_YES if edge > 0 else TradeDirection.BUY_NO
        else:
            market_implied = signal.current_price_yes
            fair = 1.0 - fair_prob_above
            edge = fair - market_implied
            trade_direction = TradeDirection.BUY_YES if edge > 0 else TradeDirection.BUY_NO

        if abs(edge) < self.min_edge:
            logger.debug(
                f"[deadline_scalper] {symbol} {signal.market_id}: "
                f"edge={edge:+.3f} below threshold, skip"
            )
            return None

        # 8. Confidence and targets (all in YES price space)
        confidence = min(0.40 + abs(edge) * 2.0, 0.90)

        if trade_direction == TradeDirection.BUY_YES:
            target = min(entry_price + abs(edge) * 0.8, 0.92)
            stop_loss = max(entry_price - abs(edge) * 0.5, 0.02)
        else:
            target = max(entry_price - abs(edge) * 0.8, 0.08)
            stop_loss = min(entry_price + abs(edge) * 0.5, 0.98)

        win_amount = target - entry_price
        loss_amount = entry_price - stop_loss
        ev = (confidence * win_amount) - ((1 - confidence) * loss_amount)

        reasoning = (
            f"{symbol} deadline scalp: spot=${spot:,.0f} strike=${strike:,.0f} "
            f"dir={direction_hint} fair={fair:.3f} implied={market_implied:.3f} "
            f"edge={edge:+.3f} {minutes_left:.0f}min left"
        )

        logger.info(f"[deadline_scalper] SIGNAL: {reasoning}")

        return TradeSignal(
            market_id=signal.market_id,
            direction=trade_direction,
            confidence=confidence,
            strategy="deadline_scalper",
            entry_price=entry_price,
            target_exit_price=target,
            stop_loss_price=stop_loss,
            expected_value=ev,
            position_size_suggestion=0,
            reasoning=reasoning,
        )
