"""Multi-agent Claude swarm for prediction market probability estimation.

Architecture:
  3 role agents run in parallel → consensus gate → final probability
  - Fundamentals: base rates, resolution criteria
  - Sentiment: price movement, volume, trader behaviour
  - Risk: tail risks, failure modes
  Blocked if std_dev of estimates > settings.swarm_consensus_threshold
"""

import asyncio
import logging
import statistics
from dataclasses import dataclass
from typing import Optional

from backend.config import settings
from backend.prompts import (
    FUNDAMENTALS_AGENT_SYSTEM,
    SENTIMENT_AGENT_SYSTEM,
    RISK_AGENT_SYSTEM,
    LLM_SCANNER_USER,
)
from backend.strategies.llm_predictor import ClaudeLLMPredictor, LLMPredictor

logger = logging.getLogger(__name__)


@dataclass
class SwarmResult:
    probability: Optional[float] = None
    estimates: list[float] = None
    std_dev: Optional[float] = None
    blocked: bool = False
    block_reason: str = ""

    def __post_init__(self):
        if self.estimates is None:
            self.estimates = []


class RolePredictor(ClaudeLLMPredictor):
    """A Claude predictor with a fixed role-specific system prompt."""

    def __init__(self, role: str, system_prompt: str):
        super().__init__()
        self.role = role
        self._system_prompt = system_prompt

    async def _single_estimate_with_text(self, market_context: dict) -> tuple[float | None, str]:
        """Returns (probability, raw_text) for Loki fact-checking."""
        try:
            from backend.services.session_memory import session_memory
            ctx = session_memory.context
            session_text = ctx.to_prompt_text() if ctx else ""
        except Exception:
            session_text = ""

        system = self._system_prompt.format(session_context=session_text)

        try:
            client = self._get_client()
            response = await client.messages.create(
                model=getattr(settings, "swarm_agent_model", "claude-haiku-4-5-20251001"),
                max_tokens=400,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": self._build_user_prompt(market_context)}],
            )
            raw = response.content[0].text
            prob = self._parse_probability(raw)
            if prob is not None:
                logger.debug(f"Swarm [{self.role}]: {prob:.3f}")
            return prob, raw
        except Exception as e:
            logger.error(f"Swarm agent [{self.role}] failed: {e}")
            return None, ""

    async def _single_estimate(self, market_context: dict) -> float | None:
        try:
            from backend.services.session_memory import session_memory
            ctx = session_memory.context
            session_text = ctx.to_prompt_text() if ctx else ""
        except Exception:
            session_text = ""

        system = self._system_prompt.format(session_context=session_text)

        try:
            client = self._get_client()
            response = await client.messages.create(
                model=getattr(settings, "swarm_agent_model", "claude-haiku-4-5-20251001"),
                max_tokens=400,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": self._build_user_prompt(market_context)}],
            )
            raw = response.content[0].text
            prob = self._parse_probability(raw)
            if prob is not None:
                logger.debug(f"Swarm [{self.role}]: {prob:.3f}")
            return prob
        except Exception as e:
            logger.error(f"Swarm agent [{self.role}] failed: {e}")
            return None


def _init_loki():
    """Initialize FactCheck with available API keys. Returns None if not configured."""
    try:
        from factcheck import FactCheck
        api_config = {}
        if settings.openai_api_key:
            api_config["OPENAI_API_KEY"] = settings.openai_api_key
        if settings.serper_api_key:
            api_config["SERPER_API_KEY"] = settings.serper_api_key
        if not api_config.get("OPENAI_API_KEY"):
            logger.warning("Loki enabled but OPENAI_API_KEY not set — fact-checking skipped")
            return None
        return FactCheck(default_model="gpt-4o-mini", api_config=api_config)
    except Exception as e:
        logger.warning(f"Loki initialization failed: {e}")
        return None


class LLMSwarm:
    """3-agent parallel swarm with consensus gate."""

    def __init__(self):
        self._agents = [
            RolePredictor("fundamentals", FUNDAMENTALS_AGENT_SYSTEM),
            RolePredictor("sentiment", SENTIMENT_AGENT_SYSTEM),
            RolePredictor("risk", RISK_AGENT_SYSTEM),
        ]
        self._loki = None  # initialized lazily

    async def _apply_loki(self, estimates: list[float], texts: list[str]) -> list[float]:
        """Discount estimates from agents whose text contains verifiable false claims."""
        if self._loki is None:
            self._loki = _init_loki()
        if self._loki is None:
            return estimates

        adjusted = list(estimates)
        for i, (est, text) in enumerate(zip(estimates, texts)):
            if not text or len(text) < 50:
                continue
            try:
                import asyncio
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(None, self._loki.check_response, text)
                # result is a dict with step_info; look for REFUTES verdicts
                verdicts = result.get("step_info", {}).get("5_claim_verify", {})
                false_claims = [
                    k for k, v in verdicts.items()
                    if isinstance(v, dict) and v.get("label", "").upper() == "REFUTES"
                ]
                if false_claims:
                    adjusted[i] = 0.5 * 0.5 + est * 0.5  # pull toward 0.5
                    logger.info(
                        f"Loki: agent {i} discounted {est:.3f}→{adjusted[i]:.3f} "
                        f"for false claim: {false_claims[0][:80]}"
                    )
            except Exception as e:
                logger.debug(f"Loki check failed for agent {i}: {e}")
        return adjusted

    async def evaluate(self, market_context: dict) -> SwarmResult:
        """Run all agents in parallel, optionally fact-check, then apply consensus gate."""
        tasks = [agent._single_estimate_with_text(market_context) for agent in self._agents]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)

        estimates = []
        agent_texts = []
        for r in raw_results:
            if isinstance(r, Exception) or not isinstance(r, tuple):
                continue
            prob, text = r
            if isinstance(prob, float):
                estimates.append(prob)
                agent_texts.append(text)

        # Loki fact-checking — discount agents with verifiably false claims
        if getattr(settings, "loki_enabled", False) and estimates:
            estimates = await self._apply_loki(estimates, agent_texts)

        if not estimates:
            return SwarmResult(blocked=True, block_reason="all agents failed")

        if len(estimates) == 1:
            return SwarmResult(probability=estimates[0], estimates=estimates, std_dev=0.0)

        std_dev = statistics.stdev(estimates)
        threshold = getattr(settings, "swarm_consensus_threshold", 0.15)

        if std_dev > threshold:
            logger.info(
                f"Swarm BLOCKED: std_dev={std_dev:.3f} > threshold={threshold:.3f}, "
                f"estimates={[f'{e:.3f}' for e in estimates]}"
            )
            return SwarmResult(
                blocked=True,
                block_reason=f"divergence={std_dev:.3f}>{threshold:.3f}",
                estimates=estimates,
                std_dev=std_dev,
            )

        # Trimmed mean (drop outlier if 3 estimates)
        sorted_est = sorted(estimates)
        if len(sorted_est) >= 3:
            final = sum(sorted_est[1:-1]) / len(sorted_est[1:-1])
        else:
            final = sum(sorted_est) / len(sorted_est)

        logger.debug(
            f"Swarm consensus: {[f'{e:.3f}' for e in estimates]} → {final:.3f} "
            f"(std={std_dev:.3f})"
        )
        return SwarmResult(probability=final, estimates=estimates, std_dev=std_dev)
