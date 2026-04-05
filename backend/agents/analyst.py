"""Analyst Agent — evaluates markets for entry signals using multiple strategies."""

import logging
from typing import Optional

from backend.config import settings
from backend.models.market import MarketSignal

from backend.models.trade import TradeSignal
from backend.services.crypto_price import crypto_price_cache
from backend.strategies.deadline_scalper import DeadlineScalper
from backend.strategies.edge_detector import EdgeDetector
from backend.strategies.mean_reversion import MeanReversionStrategy
from backend.strategies.momentum import MomentumStrategy
from backend.strategies.scalper import ScalperStrategy

logger = logging.getLogger(__name__)

# Maximum markets to evaluate with LLM per cycle (controls API cost)
LLM_EVAL_LIMIT = 5


class AnalystAgent:
    """Evaluates flagged markets using multiple strategies and ranks by EV."""

    def __init__(self):
        self.momentum = MomentumStrategy()
        self.mean_reversion = MeanReversionStrategy()
        self.deadline_scalper = DeadlineScalper(
            price_cache=crypto_price_cache,
            min_minutes=settings.deadline_scalp_min_minutes,
            max_minutes=settings.deadline_scalp_max_minutes,
        )
        self.scalper = ScalperStrategy()
        self.edge_detector = EdgeDetector(min_ev=settings.min_ev_threshold)
        self._last_signals: list[TradeSignal] = []
        self._analysis_count = 0

        # Optional LLM strategy (only if enabled and API key present)
        self.llm_strategy = None
        if settings.llm_strategy_enabled and settings.anthropic_api_key:
            try:
                from backend.strategies.llm_predictor import ClaudeLLMPredictor, OllamaLLMPredictor
                from backend.strategies.llm_strategy import LLMStrategy

                if settings.llm_predictor_backend == "ollama":
                    predictor = OllamaLLMPredictor()
                else:
                    predictor = ClaudeLLMPredictor()

                self.llm_strategy = LLMStrategy(
                    predictor=predictor,
                    calibration_offset=settings.llm_calibration_offset,
                )
                logger.info(f"LLM strategy enabled (backend: {settings.llm_predictor_backend})")
            except Exception as e:
                logger.error(f"Failed to initialize LLM strategy: {e}")

    @property
    def latest_signals(self) -> list[TradeSignal]:
        return self._last_signals.copy()

    @property
    def analysis_count(self) -> int:
        return self._analysis_count

    async def analyze(self, market_signals: list[MarketSignal]) -> list[TradeSignal]:
        """Run all strategies on flagged markets and return ranked trade signals."""
        self._analysis_count += 1
        all_trade_signals: list[TradeSignal] = []

        # Track how many markets we've sent to LLM this cycle
        llm_evals_this_cycle = 0

        for ms in market_signals:
            allow_llm = self.llm_strategy is not None and llm_evals_this_cycle < LLM_EVAL_LIMIT
            signals = await self._evaluate_with_all_strategies(ms, allow_llm=allow_llm)
            if allow_llm and signals:
                llm_evals_this_cycle += 1
            all_trade_signals.extend(signals)

        # Filter by EV and rank
        ranked = self.edge_detector.rank_signals(all_trade_signals)
        self._last_signals = ranked

        logger.info(
            f"Analysis #{self._analysis_count}: {len(market_signals)} markets → "
            f"{len(all_trade_signals)} raw signals → {len(ranked)} with positive EV"
        )

        return ranked

    async def _evaluate_with_all_strategies(
        self, signal: MarketSignal, allow_llm: bool = False
    ) -> list[TradeSignal]:
        """Run a single market through all strategies. Returns ONE signal per market max."""
        results = []

        # Sync strategies
        strategies = [
            ("momentum", self.momentum),
            ("mean_reversion", self.mean_reversion),
            ("deadline_scalper", self.deadline_scalper),
            ("scalper", self.scalper),
        ]

        for name, strategy in strategies:
            try:
                trade_signal = strategy.evaluate(signal)
                if trade_signal:
                    results.append(trade_signal)
            except Exception as e:
                logger.error(f"Strategy {name} error on {signal.market_id}: {e}")

        # Async LLM strategy (optional)
        if allow_llm and self.llm_strategy:
            try:
                llm_signal = await self.llm_strategy.evaluate(signal)
                if llm_signal:
                    results.append(llm_signal)
            except Exception as e:
                logger.error(f"LLM strategy error on {signal.market_id}: {e}")

        if not results:
            return []

        # Pick dominant direction (most votes)
        from collections import Counter
        directions = [s.direction for s in results]
        dominant_dir, count = Counter(directions).most_common(1)[0]

        agreeing = [s for s in results if s.direction == dominant_dir]
        best = max(agreeing, key=lambda s: s.expected_value)
        confirming = [s.strategy for s in agreeing]

        best.confirming_strategies = confirming
        best.reasoning = f"[{' + '.join(confirming)}] " + best.reasoning

        if count >= 2:
            # Multi-strategy confirmation — full confidence boost
            best.confidence = min(best.confidence + 0.10, 0.95)
        else:
            # Single strategy — trade allowed but with reduced confidence
            best.confidence = min(best.confidence * 0.85, 0.80)

        # Apply global confidence ceiling — clamp overconfident estimates
        # until LLM calibration pipeline is live and Brier score drops below 0.15
        original_conf = best.confidence
        best.confidence = min(best.confidence, settings.max_confidence_cap)
        if best.confidence < original_conf:
            logger.debug(
                f"Confidence clamped from {original_conf:.2f} to {best.confidence:.2f} "
                f"for market {best.market_id}"
            )

        # Return only the single best signal
        return [best]

    async def analyze_single(self, signal: MarketSignal) -> Optional[TradeSignal]:
        """Analyze a single market and return best signal if any."""
        results = await self._evaluate_with_all_strategies(signal, allow_llm=True)
        ranked = self.edge_detector.rank_signals(results)
        return ranked[0] if ranked else None
