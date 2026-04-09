"""Analyst Agent — evaluates markets for entry signals using multiple strategies."""

import logging
from typing import Optional

from backend.config import settings
from backend.models.market import MarketSignal

from backend.models.trade import TradeSignal, TradeDirection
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
        self.llm_swarm = None
        if settings.anthropic_api_key:
            if getattr(settings, "swarm_enabled", False):
                try:
                    from backend.strategies.llm_swarm import LLMSwarm
                    self.llm_swarm = LLMSwarm()
                    logger.info("Multi-agent swarm enabled (3 role agents)")
                except Exception as e:
                    logger.error(f"Failed to initialize LLM swarm: {e}")
            elif settings.llm_strategy_enabled:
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
            allow_llm = (
                (self.llm_strategy is not None or self.llm_swarm is not None)
                and llm_evals_this_cycle < LLM_EVAL_LIMIT
            )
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

        # Async LLM strategy or swarm (optional, mutually exclusive)
        if allow_llm and self.llm_swarm:
            try:
                from backend.strategies.llm_strategy import platt_scale
                MARKET_WEIGHT = 0.67
                context = {
                    "question": signal.question,
                    "yes_price": signal.current_price_yes,
                    "no_price": signal.current_price_no,
                    "volume_24h": signal.volume_24h,
                    "liquidity": signal.liquidity,
                    "time_to_resolution": str(signal.time_to_resolution),
                    "category": signal.category,
                }
                swarm_result = await self.llm_swarm.evaluate(context)
                if not swarm_result.blocked and swarm_result.probability is not None:
                    from backend.models.trade import TradeDirection, TradeSignal
                    raw_prob = swarm_result.probability
                    extremized = platt_scale(raw_prob, 1.5)
                    market_price = signal.current_price_yes
                    blended = MARKET_WEIGHT * market_price + (1 - MARKET_WEIGHT) * extremized
                    llm_edge = extremized - market_price
                    min_edge = 0.05
                    if abs(llm_edge) >= min_edge:
                        if llm_edge > 0:
                            direction = TradeDirection.BUY_YES
                            target = min(market_price + abs(llm_edge) * 0.6, 0.95)
                            stop = max(market_price - abs(llm_edge) * 0.4, 0.05)
                        else:
                            direction = TradeDirection.BUY_NO
                            target = max(market_price - abs(llm_edge) * 0.6, 0.05)
                            stop = min(market_price + abs(llm_edge) * 0.4, 0.95)
                        confidence = min(0.3 + abs(llm_edge) * 2, 0.80)
                        swarm_signal = TradeSignal(
                            market_id=signal.market_id,
                            direction=direction,
                            confidence=confidence,
                            strategy="llm_swarm",
                            entry_price=market_price,
                            target_exit_price=target,
                            stop_loss_price=stop,
                            expected_value=abs(llm_edge) * confidence * (1 - MARKET_WEIGHT),
                            position_size_suggestion=0.0,
                            reasoning=(
                                f"Swarm raw={raw_prob:.3f} (std={swarm_result.std_dev:.3f}) "
                                f"→ Platt={extremized:.3f}, edge={llm_edge:+.3f}"
                            ),
                        )
                        results.append(swarm_signal)
                elif swarm_result.blocked:
                    logger.info(f"Swarm blocked for {signal.market_id}: {swarm_result.block_reason}")
            except Exception as e:
                logger.error(f"LLM swarm error on {signal.market_id}: {e}")
        elif allow_llm and self.llm_strategy:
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
