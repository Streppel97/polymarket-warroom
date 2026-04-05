"""Claude API integration — sends daily reports for AI analysis."""

import json
import logging
import os
from datetime import datetime

from backend.config import settings
from backend.prompts import DAILY_ANALYST_SYSTEM, DAILY_ANALYST_USER

logger = logging.getLogger(__name__)

REVIEWS_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "reviews")


async def analyze_daily_report(report: dict) -> dict | None:
    """Send daily report to Claude Sonnet and get structured recommendations.

    Returns parsed JSON analysis or None on failure.
    Saves the review to reviews/claude_review_YYYY-MM-DD.json.
    """
    if not settings.anthropic_api_key:
        logger.debug("No ANTHROPIC_API_KEY configured, skipping Claude analysis")
        return None

    try:
        from anthropic import AsyncAnthropic
    except ImportError:
        logger.error("anthropic package not installed — run: pip install anthropic")
        return None

    client = AsyncAnthropic(api_key=settings.anthropic_api_key)

    report_json = json.dumps(report, indent=2, default=str)
    user_prompt = DAILY_ANALYST_USER.format(report_json=report_json)

    try:
        response = await client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=2000,
            # Use cache_control on system prompt — cached after first call,
            # saves ~90% on input tokens for subsequent calls (5 min TTL)
            system=[{
                "type": "text",
                "text": DAILY_ANALYST_SYSTEM,
                "cache_control": {"type": "ephemeral"},
            }],
            messages=[{"role": "user", "content": user_prompt}],
        )

        raw_text = response.content[0].text.strip()

        # Parse the JSON response
        try:
            analysis = json.loads(raw_text)
        except json.JSONDecodeError:
            # Try extracting JSON from markdown fences
            if "```" in raw_text:
                start = raw_text.find("{")
                end = raw_text.rfind("}") + 1
                if start >= 0 and end > start:
                    analysis = json.loads(raw_text[start:end])
                else:
                    raise
            else:
                raise

        # Add metadata
        analysis["analyzed_at"] = datetime.utcnow().isoformat()
        analysis["report_date"] = report.get("date", "unknown")
        analysis["model"] = "claude-sonnet-4-20250514"

        # Save to reviews directory
        _save_review(analysis)

        logger.info(
            f"Claude analysis complete for {report.get('date')}: "
            f"{len(analysis.get('strategy_recommendations', []))} strategy recs, "
            f"{len(analysis.get('risk_adjustments', []))} risk adjustments"
        )

        return analysis

    except Exception as e:
        logger.error(f"Claude analysis failed: {e}")
        return None


def _save_review(analysis: dict):
    """Save analysis to reviews/claude_review_YYYY-MM-DD.json."""
    try:
        os.makedirs(REVIEWS_DIR, exist_ok=True)
        date_str = analysis.get("report_date", datetime.utcnow().date().isoformat())
        filepath = os.path.join(REVIEWS_DIR, f"claude_review_{date_str}.json")
        with open(filepath, "w") as f:
            json.dump(analysis, f, indent=2, default=str)
        logger.info(f"Claude review saved to {filepath}")
    except Exception as e:
        logger.error(f"Failed to save Claude review: {e}")
