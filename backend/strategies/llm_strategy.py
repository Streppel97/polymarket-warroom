"""LLM-based trading strategy with MixMCP blending and Platt scaling calibration.

Research basis:
- MixMCP: p_mix = alpha * p_market + (1 - alpha) * p_llm (optimal alpha ~0.67)
- Platt scaling: extremize on log-odds to correct LLM hedging toward 0.5
- Multi-run ensembling handled by the predictor layer (3 runs, trimmed mean)
"""

import logging
import math
from typing import Optional

from backend.config import settings
from backend.models.market import MarketSignal
from backend.models.trade import TradeDirection, TradeSignal
from backend.strategies.llm_predictor import LLMPredictor, PredictionCache

logger = logging.getLogger(__name__)

# MixMCP weight: how much to trust market vs LLM
# Research optimal: 0.67 market, 0.33 LLM
MARKET_WEIGHT = 0.67


def platt_scale(prob: float, temperature: float = 1.5) -> float:
    """Apply Platt scaling (extremization) on log-odds to correct hedging toward 0.5.

    LLMs systematically hedge toward 0.5. Platt scaling converts to log-odds,
    multiplies by temperature > 1 to push away from 0.5, then converts back.

    temperature > 1.0 = extremize (push away from 0.5)
    temperature < 1.0 = compress (pull toward 0.5)
    temperature = 1.0 = no change
    """
    # Clamp to avoid log(0)
    prob = max(0.01, min(0.99, prob))

    # Convert to log-odds
    log_odds = math.log(prob / (1 - prob))

    # Apply temperature scaling
    scaled_log_odds = log_odds * temperature

    # Convert back to probability
    return 1.0 / (1.0 + math.exp(-scaled_log_odds))


class LLMStrategy:
    """Strategy that uses LLM probability estimation with:
    1. Multi-run ensembling (in predictor layer)
    2. Platt scaling for calibration correction
    3. MixMCP blending (2/3 market + 1/3 LLM)
    4. Edge detection against the blended estimate
    """

    def __init__(
        self,
        predictor: LLMPredictor,
        calibration_offset: float = 0.1,
        min_edge: float = 0.05,
    ):
        self.predictor = predictor
        self.calibration_offset = calibration_offset
        self.min_edge = min_edge
        self._cache = PredictionCache(ttl_seconds=getattr(settings, "llm_cache_ttl", 1800))
        # Platt scaling temperature: >1 extremizes, correcting LLM hedging
        self.platt_temperature = 1.5

    async def evaluate(self, signal: MarketSignal) -> Optional[TradeSignal]:
        """Evaluate a market using the full LLM pipeline:
        1. Get raw LLM probability (ensembled)
        2. Apply Platt scaling (extremization)
        3. Blend with market price (MixMCP)
        4. Compare blended estimate to market price for edge
        """
        # Check cache first
        cached = self._cache.get(signal.market_id)
        if cached is not None:
            raw_prob = cached
        else:
            context = {
                "question": signal.question,
                "yes_price": signal.current_price_yes,
                "no_price": signal.current_price_no,
                "volume_24h": signal.volume_24h,
                "liquidity": signal.liquidity,
                "time_to_resolution": str(signal.time_to_resolution),
                "category": signal.category,
            }

            raw_prob = await self.predictor.estimate_probability(context)
            if raw_prob is None:
                return None

            self._cache.set(signal.market_id, raw_prob)

        # Step 1: Platt scaling — correct hedging toward 0.5
        extremized = platt_scale(raw_prob, self.platt_temperature)

        # Step 2: MixMCP blending — 2/3 market + 1/3 LLM
        market_price = signal.current_price_yes
        blended = MARKET_WEIGHT * market_price + (1 - MARKET_WEIGHT) * extremized

        # Step 3: Edge detection — compare blended to market
        edge = blended - market_price
        # Since blended includes market_price, the effective edge comes from LLM disagreement
        # Simplify: edge = (1 - MARKET_WEIGHT) * (extremized - market_price)
        llm_edge = extremized - market_price

        if abs(llm_edge) < self.min_edge:
            return None

        # Determine direction based on LLM's view
        if llm_edge > 0:
            direction = TradeDirection.BUY_YES
            entry_price = market_price
            target = min(market_price + abs(llm_edge) * 0.6, 0.95)
            stop = max(market_price - abs(llm_edge) * 0.4, 0.05)
        else:
            direction = TradeDirection.BUY_NO
            entry_price = market_price
            target = max(market_price - abs(llm_edge) * 0.6, 0.05)
            stop = min(market_price + abs(llm_edge) * 0.4, 0.95)

        # Confidence scales with edge magnitude but stays conservative
        confidence = min(0.3 + abs(llm_edge) * 2, 0.80)

        return TradeSignal(
            market_id=signal.market_id,
            direction=direction,
            confidence=confidence,
            strategy="llm_predictor",
            entry_price=entry_price,
            target_exit_price=target,
            stop_loss_price=stop,
            expected_value=abs(llm_edge) * confidence * (1 - MARKET_WEIGHT),
            position_size_suggestion=0.0,
            reasoning=(
                f"LLM raw={raw_prob:.3f} → Platt={extremized:.3f} → "
                f"MixMCP={blended:.3f} (mkt={market_price:.3f}), "
                f"llm_edge={llm_edge:+.3f}"
            ),
        )
