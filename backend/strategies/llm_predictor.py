"""Swappable LLM backends for probability estimation with multi-run ensembling."""

import asyncio
import logging
import re
import time
from abc import ABC, abstractmethod
from statistics import mean

from backend.config import settings
from backend.prompts import LLM_SCANNER_SYSTEM, LLM_SCANNER_USER

def _get_system_prompt() -> str:
    """Build system prompt with session context if available."""
    try:
        from backend.services.session_memory import session_memory
        ctx = session_memory.context
        session_text = ctx.to_prompt_text() if ctx else ""
    except Exception:
        session_text = ""
    return LLM_SCANNER_SYSTEM.format(session_context=session_text)

logger = logging.getLogger(__name__)

# Number of runs for ensembling — overridden by settings.llm_ensemble_runs at runtime
ENSEMBLE_RUNS = 1


class LLMPredictor(ABC):
    """Abstract base class for LLM-based probability estimators."""

    @abstractmethod
    async def _single_estimate(self, market_context: dict) -> float | None:
        """Single LLM call returning a probability or None."""

    async def estimate_probability(self, market_context: dict) -> float | None:
        """Multi-run ensembled estimate with trimmed mean.

        Runs ENSEMBLE_RUNS calls in parallel, drops the highest and lowest (if >=3 runs),
        and returns the mean of the remaining estimates.
        """
        async def _safe_run(i: int) -> float | None:
            try:
                return await self._single_estimate(market_context)
            except Exception as e:
                logger.error(f"Ensemble run {i+1} failed: {e}")
                return None

        n_runs = getattr(settings, "llm_ensemble_runs", ENSEMBLE_RUNS)
        results = await asyncio.gather(*[_safe_run(i) for i in range(n_runs)])
        estimates = [r for r in results if r is not None]

        if not estimates:
            return None

        if len(estimates) >= 3:
            # Trimmed mean: drop highest and lowest
            estimates.sort()
            trimmed = estimates[1:-1]
            result = mean(trimmed)
        else:
            result = mean(estimates)

        logger.debug(
            f"LLM ensemble: {len(estimates)} runs, "
            f"raw={[f'{e:.3f}' for e in estimates]}, result={result:.3f}"
        )
        return result

    def _build_user_prompt(self, ctx: dict) -> str:
        return LLM_SCANNER_USER.format(
            question=ctx["question"],
            yes_price=ctx["yes_price"],
            no_price=ctx["no_price"],
            volume_24h=ctx["volume_24h"],
            liquidity=ctx["liquidity"],
            time_to_resolution=ctx["time_to_resolution"],
            category=ctx["category"],
        )

    def _parse_probability(self, text: str) -> float | None:
        """Extract probability from CoT response.

        Primary: look for 'PROBABILITY: 0.XX' marker on its own line.
        Fallback: last 0.X decimal in the text (legacy behaviour).
        """
        # Primary: structured marker
        m = re.search(r'PROBABILITY:\s*(0\.\d+)', text, re.IGNORECASE)
        if m:
            return max(0.01, min(0.99, float(m.group(1))))

        # Fallback: last decimal number in the response
        matches = re.findall(r'\b0\.\d+\b', text)
        if matches:
            return max(0.01, min(0.99, float(matches[-1])))

        # Last resort: plain number on the last non-empty line
        for line in reversed(text.strip().split('\n')):
            line = line.strip()
            try:
                return max(0.01, min(0.99, float(line)))
            except ValueError:
                continue

        return None


class ClaudeLLMPredictor(LLMPredictor):
    """Uses Claude API to estimate market probabilities with CoT reasoning."""

    def __init__(self):
        self._client = None

    def _get_client(self):
        if self._client is None:
            from anthropic import AsyncAnthropic
            self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)
        return self._client

    async def _single_estimate(self, market_context: dict) -> float | None:
        try:
            client = self._get_client()
            response = await client.messages.create(
                model=getattr(settings, "llm_model", "claude-haiku-4-5-20251001"),
                max_tokens=500,
                system=[{
                    "type": "text",
                    "text": _get_system_prompt(),
                    "cache_control": {"type": "ephemeral"},
                }],
                messages=[{"role": "user", "content": self._build_user_prompt(market_context)}],
            )
            raw = response.content[0].text
            return self._parse_probability(raw)
        except Exception as e:
            logger.error(f"Claude probability estimation failed: {e}")
            return None


class OllamaLLMPredictor(LLMPredictor):
    """Uses local Ollama models for probability estimation."""

    def __init__(self, base_url: str | None = None, model: str | None = None):
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.model = model or settings.ollama_model

    async def _single_estimate(self, market_context: dict) -> float | None:
        try:
            import httpx

            payload = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": _get_system_prompt()},
                    {"role": "user", "content": self._build_user_prompt(market_context)},
                ],
                "stream": False,
            }

            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(f"{self.base_url}/api/chat", json=payload)
                resp.raise_for_status()
                data = resp.json()

            raw = data["message"]["content"]
            return self._parse_probability(raw)
        except Exception as e:
            logger.error(f"Ollama probability estimation failed: {e}")
            return None


class PredictionCache:
    """Simple TTL cache for LLM probability estimates."""

    def __init__(self, ttl_seconds: int = 300):
        self._cache: dict[str, tuple[float, float]] = {}
        self._ttl = ttl_seconds

    def get(self, market_id: str) -> float | None:
        entry = self._cache.get(market_id)
        if entry is None:
            return None
        prob, ts = entry
        if time.time() - ts > self._ttl:
            del self._cache[market_id]
            return None
        return prob

    def set(self, market_id: str, prob: float):
        self._cache[market_id] = (prob, time.time())
