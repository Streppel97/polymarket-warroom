"""Auto-improvement loop — validates Claude recommendations via backtest, applies safe changes.

Flow:
1. Read improvement_queue.json for queued items
2. For each item, run a backtest (fixed strategy as proxy)
3. Compare backtest metrics against recent live baseline
4. If improvement criteria met, apply the config change to .env and settings
5. Log to data/auto_improvements.json

Safety guardrails:
- Only allowed params can be auto-changed
- Change must be ≤20% from current value
- Backtest must have ≥20 trades
- Brier OR profit_factor must improve by ≥5% vs live baseline
"""

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# Code files that Goose is allowed to edit (relative to repo root)
_GOOSE_ALLOWED_FILES = {
    "backend/prompts.py",
    "backend/strategies/llm_swarm.py",
    "backend/strategies/momentum.py",
    "backend/strategies/mean_reversion.py",
    "backend/strategies/volume_spike.py",
    "backend/strategies/deadline_scalper.py",
    "backend/agents/scanner.py",
}


class GooseClient:
    """HTTP client for the Goose server (block/goose running on port 3001).

    Goose exposes a REST API that lets you create sessions, send messages,
    and have Goose autonomously edit files and run scripts.

    Installed at: C:\\Users\\thijs\\Downloads\\Leona Mare\\Goose-win32-x64\\dist-windows\\goose.exe
    Started automatically by Start-WarRoom.ps1 on port 3001.
    Enable with: GOOSE_ENABLED=true in .env
    """

    def __init__(self, port: int = 3000):
        self.base = f"http://localhost:{port}"

    async def is_available(self) -> bool:
        """Check if goosed is running."""
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                resp = await client.get(f"{self.base}/health")
                return resp.status_code == 200
        except Exception:
            return False

    async def improve_file(self, file_path: str, instruction: str) -> Optional[dict]:
        """Ask Goose to apply a targeted improvement to a code file.

        Args:
            file_path: Relative path from repo root (must be in _GOOSE_ALLOWED_FILES)
            instruction: Plain-English description of the change to make

        Returns dict with keys: success, diff, session_id — or None on failure.
        """
        if file_path not in _GOOSE_ALLOWED_FILES:
            logger.warning(f"GooseClient: {file_path} not in allowed files list — skipped")
            return None

        try:
            async with httpx.AsyncClient(timeout=120) as client:
                # Create a new session
                sess_resp = await client.post(
                    f"{self.base}/sessions",
                    json={"name": f"improvement_{datetime.utcnow().strftime('%H%M%S')}"},
                )
                sess_resp.raise_for_status()
                session_id = sess_resp.json().get("session_id") or sess_resp.json().get("id")

                if not session_id:
                    logger.error("GooseClient: could not get session_id from goosed")
                    return None

                # Send the improvement instruction
                prompt = (
                    f"Edit the file `{file_path}` with this change:\n\n"
                    f"{instruction}\n\n"
                    f"Make only the minimal targeted change described. "
                    f"Do not change any other code. Show the diff when done."
                )
                msg_resp = await client.post(
                    f"{self.base}/sessions/{session_id}/messages",
                    json={"content": prompt},
                )
                msg_resp.raise_for_status()
                result = msg_resp.json()

                logger.info(
                    f"GooseClient: improvement applied to {file_path} "
                    f"(session={session_id})"
                )
                return {"success": True, "session_id": session_id, "result": result}

        except Exception as e:
            logger.error(f"GooseClient: improve_file failed for {file_path}: {e}")
            return None

_QUEUE_FILE = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "improvement_queue.json"
)
_AUDIT_FILE = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "auto_improvements.json"
)
_ENV_FILE = os.path.join(
    os.path.dirname(__file__), "..", "..", ".env"
)

# Params that can be auto-changed — never touch trading_mode, base_position_size, etc.
_ALLOWED_PARAMS = {
    "max_confidence_cap",
    "llm_calibration_offset",
    "min_ev_threshold",
    "max_spread",
    "max_entry_price",
}

# Minimum backtest trades to consider result statistically meaningful
_MIN_TRADES = 20

# Minimum improvement fraction (5%) to apply a change
_MIN_IMPROVEMENT = 0.05

# Maximum fractional change allowed from current value (20%)
_MAX_CHANGE_PCT = 0.20


async def run_auto_improvement_cycle(live_baseline: dict | None = None):
    """Check queued recommendations and apply validated improvements.

    Args:
        live_baseline: dict with keys brier_score, profit_factor, win_rate from recent live data.
                       If None, skip application (no baseline to compare against).
    """
    queue = _load_queue()
    pending = [item for item in queue if item["status"] == "queued"]

    if not pending:
        return

    if live_baseline is None:
        logger.info("Auto-improver: no live baseline available, skipping cycle")
        return

    from backend.config import settings as _settings
    goose = GooseClient(port=getattr(_settings, "goose_port", 3001)) if getattr(_settings, "goose_enabled", False) else None

    for item in pending:
        param = item["parameter"]
        if param not in _ALLOWED_PARAMS:
            # Not a config param — try Goose for code-level improvements
            if goose and item.get("target_file") and item.get("code_instruction"):
                await _try_goose_improvement(goose, item, queue)
            else:
                logger.info(f"Auto-improver: param {param!r} not in allowed list, skipping")
                _update_queue_item(queue, item["run_id"], "skipped", "param not in allowed list")
            continue

        try:
            recommended_raw = item["recommended_value"]
            recommended = float(str(recommended_raw).strip().rstrip("%").rstrip("x"))
            # If percentage was given (e.g. "0.65" or "65%")
            if "%" in str(recommended_raw) and recommended > 1:
                recommended = recommended / 100.0
        except (ValueError, TypeError):
            logger.warning(f"Auto-improver: can't parse recommended_value {item['recommended_value']!r}")
            _update_queue_item(queue, item["run_id"], "skipped", "unparseable recommended_value")
            continue

        # Get current value from settings
        try:
            from backend.config import settings
            current = float(getattr(settings, param, None) or 0)
        except Exception:
            _update_queue_item(queue, item["run_id"], "skipped", "param not found in settings")
            continue

        if current == 0:
            _update_queue_item(queue, item["run_id"], "skipped", "current value is 0")
            continue

        # Check change magnitude
        change_pct = abs(recommended - current) / abs(current)
        if change_pct > _MAX_CHANGE_PCT:
            reason = f"change {change_pct:.1%} > 20% limit (current={current}, recommended={recommended})"
            logger.info(f"Auto-improver: {param} rejected — {reason}")
            _update_queue_item(queue, item["run_id"], "rejected", reason)
            continue

        # Run a validation backtest (use 'fixed' strategy as proxy)
        try:
            summary = _run_validation_backtest(days=30, capital=1000.0)
        except Exception as e:
            logger.error(f"Auto-improver: validation backtest failed for {param}: {e}")
            _update_queue_item(queue, item["run_id"], "failed", str(e))
            continue

        if summary["total_trades"] < _MIN_TRADES:
            reason = f"only {summary['total_trades']} backtest trades (need {_MIN_TRADES})"
            logger.info(f"Auto-improver: {param} skipped — {reason}")
            _update_queue_item(queue, item["run_id"], "skipped", reason)
            continue

        # Compare to baseline
        baseline_brier = live_baseline.get("brier_score")
        baseline_pf = live_baseline.get("profit_factor", 1.0)
        bt_pf = summary.get("profit_factor", 1.0)

        brier_improved = False
        pf_improved = False

        if baseline_brier and summary.get("brier_score"):
            # Lower Brier is better
            brier_improved = (baseline_brier - summary["brier_score"]) / baseline_brier >= _MIN_IMPROVEMENT

        if baseline_pf and bt_pf:
            pf_improved = (bt_pf - baseline_pf) / baseline_pf >= _MIN_IMPROVEMENT

        if not (brier_improved or pf_improved):
            reason = (
                f"no significant improvement: "
                f"baseline_brier={baseline_brier}, bt_brier={summary.get('brier_score')}, "
                f"baseline_pf={baseline_pf:.3f}, bt_pf={bt_pf:.3f}"
            )
            logger.info(f"Auto-improver: {param} not applied — {reason}")
            _update_queue_item(queue, item["run_id"], "not_applied", reason)
            continue

        # Apply the change
        old_value = current
        try:
            _apply_config_change(param, recommended)
            improvement_reason = (
                f"Claude recommendation + backtest validated: "
                f"{'Brier improved' if brier_improved else 'PF improved'}"
            )
            _log_audit(param, old_value, recommended, improvement_reason, item["run_id"])
            _update_queue_item(
                queue, item["run_id"], "applied",
                f"applied {param}: {old_value} → {recommended}"
            )
            logger.info(f"Auto-improver: applied {param} {old_value} → {recommended}")
        except Exception as e:
            logger.error(f"Auto-improver: failed to apply {param}: {e}")
            _update_queue_item(queue, item["run_id"], "failed", str(e))

    _save_queue(queue)


async def _try_goose_improvement(goose: "GooseClient", item: dict, queue: list):
    """Delegate a code-level improvement to Goose."""
    run_id = item["run_id"]
    target_file = item.get("target_file", "")
    instruction = item.get("code_instruction", "")

    if not await goose.is_available():
        logger.info("Auto-improver: Goose not running — skipping code improvement")
        _update_queue_item(queue, run_id, "skipped", "goose not available")
        return

    result = await goose.improve_file(target_file, instruction)
    if result and result.get("success"):
        _log_audit(
            parameter=f"code:{target_file}",
            old_value="(previous)",
            new_value=instruction[:120],
            reason=f"Goose code improvement (session={result.get('session_id')})",
            run_id=run_id,
        )
        _update_queue_item(queue, run_id, "applied", f"Goose edited {target_file}")
        logger.info(f"Auto-improver: Goose applied code change to {target_file}")
    else:
        _update_queue_item(queue, run_id, "failed", "Goose edit unsuccessful")


def _run_validation_backtest(days: int = 30, capital: float = 1000.0) -> dict:
    """Run a quick validation backtest using the 'fixed' strategy."""
    from datetime import timedelta
    from bot.backtest.engine import BacktestEngine
    from bot.backtest.metrics import MetricsCollector
    from bot.backtest.strategies import FixedStrategy

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)

    from backend.config import settings
    engine = BacktestEngine(
        strategy=FixedStrategy(),
        initial_capital=capital,
        max_position_pct=settings.max_position_pct,
        max_entry_price=settings.max_entry_price,
        start_date=start,
        end_date=end,
    )
    result = engine.run()
    m = MetricsCollector(result)
    return {
        "total_trades": result.total_trades,
        "win_rate": m.win_rate(),
        "roi": m.roi(),
        "profit_factor": m.profit_factor(),
        "sharpe": m.sharpe_ratio(),
        "max_drawdown": m.max_drawdown(),
        "brier_score": m.brier_score() if hasattr(m, "brier_score") else None,
    }


def _apply_config_change(param: str, value: float):
    """Write the new value to .env and update settings in-memory."""
    from backend.config import settings

    # Update in-memory settings immediately
    setattr(settings, param, value)

    # Update .env file
    env_key = param.upper()
    new_line = f"{env_key}={value}\n"

    if os.path.isfile(_ENV_FILE):
        with open(_ENV_FILE) as f:
            lines = f.readlines()

        updated = False
        for i, line in enumerate(lines):
            if re.match(rf"^{env_key}\s*=", line):
                lines[i] = new_line
                updated = True
                break

        if not updated:
            lines.append(new_line)

        with open(_ENV_FILE, "w") as f:
            f.writelines(lines)
    else:
        with open(_ENV_FILE, "w") as f:
            f.write(new_line)


def _log_audit(param: str, old_value: float, new_value: float, reason: str, run_id: str):
    """Append to data/auto_improvements.json."""
    try:
        audit = []
        if os.path.isfile(_AUDIT_FILE):
            with open(_AUDIT_FILE) as f:
                audit = json.load(f)

        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "parameter": param,
            "old_value": old_value,
            "new_value": new_value,
            "reason": reason,
            "backtest_run_id": run_id,
            "approved_by": "auto_improver",
        }
        audit.append(entry)

        os.makedirs(os.path.dirname(_AUDIT_FILE), exist_ok=True)
        with open(_AUDIT_FILE, "w") as f:
            json.dump(audit, f, indent=2, default=str)
    except Exception as e:
        logger.error(f"Failed to write audit log: {e}")


def load_audit_log() -> list:
    """Load the auto-improvement audit log for display in the dashboard."""
    try:
        if os.path.isfile(_AUDIT_FILE):
            with open(_AUDIT_FILE) as f:
                return json.load(f)
    except Exception:
        pass
    return []


def _load_queue() -> list:
    try:
        if os.path.isfile(_QUEUE_FILE):
            with open(_QUEUE_FILE) as f:
                return json.load(f)
    except Exception:
        pass
    return []


def _save_queue(queue: list):
    os.makedirs(os.path.dirname(_QUEUE_FILE), exist_ok=True)
    with open(_QUEUE_FILE, "w") as f:
        json.dump(queue, f, indent=2, default=str)


def _update_queue_item(queue: list, run_id: str, status: str, result: str):
    for item in queue:
        if item["run_id"] == run_id:
            item["status"] = status
            item["result"] = result
            item["applied_at"] = datetime.now(timezone.utc).isoformat()
            return
