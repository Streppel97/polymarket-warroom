"""FastAPI backend — REST + WebSocket for the Polymarket War Room."""

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, Body
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# Validation patterns
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

from backend.agents.analyst import AnalystAgent
from backend.agents.executor import ExecutorAgent
from backend.agents.risk_manager import RiskManager
from backend.agents.scanner import ScannerAgent
from backend.config import TradingMode, settings
from backend.db.database import init_db
from backend.services.crypto_price import crypto_price_cache
from backend.services.claude_analyst import analyze_daily_report, REVIEWS_DIR
from backend.services.daily_report import generate_daily_report, REPORTS_DIR
from backend.services.metrics_export import export_daily_metrics
from backend.services.paper_trading import PaperTradingEngine
from backend.services.polymarket_client import PolymarketClient
from backend.services.portfolio_tracker import PortfolioTracker
from backend.services.telegram import TelegramNotifier
from backend.services.auto_improver import run_auto_improvement_cycle, load_audit_log
from backend.services.session_memory import session_memory
from backend.services.whale_tracker import whale_tracker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Global instances
client: Optional[PolymarketClient] = None
paper_engine: Optional[PaperTradingEngine] = None
scanner: Optional[ScannerAgent] = None
analyst: Optional[AnalystAgent] = None
risk_manager: Optional[RiskManager] = None
executor: Optional[ExecutorAgent] = None
portfolio_tracker: Optional[PortfolioTracker] = None
pipeline_task: Optional[asyncio.Task] = None
snapshot_task: Optional[asyncio.Task] = None
report_task: Optional[asyncio.Task] = None
crypto_price_task: Optional[asyncio.Task] = None
whale_task: Optional[asyncio.Task] = None
_last_daily_report: Optional[dict] = None
telegram: Optional[TelegramNotifier] = None

# WebSocket connections
ws_connections: set[WebSocket] = set()

# Backtest run index (in-memory + persisted to data/backtest_runs.json)
_BACKTEST_RUNS_FILE = os.path.join(
    os.path.dirname(__file__), "..", "data", "backtest_runs.json"
)
_backtest_runs: dict[str, dict] = {}

_BACKTEST_STRATEGIES = [
    "current",
    "fixed",
    "edge_only",
    "mean_reversion",
    "category_specialist",
]


def _load_backtest_runs():
    global _backtest_runs
    try:
        if os.path.isfile(_BACKTEST_RUNS_FILE):
            with open(_BACKTEST_RUNS_FILE) as f:
                _backtest_runs = json.load(f)
    except Exception:
        _backtest_runs = {}


def _save_backtest_runs():
    os.makedirs(os.path.dirname(_BACKTEST_RUNS_FILE), exist_ok=True)
    with open(_BACKTEST_RUNS_FILE, "w") as f:
        json.dump(_backtest_runs, f, indent=2)


async def crypto_price_loop():
    """Refresh BTC/ETH/SOL spot prices every 30 seconds."""
    while True:
        try:
            await crypto_price_cache.refresh()
        except Exception as e:
            logger.error(f"Crypto price refresh error: {e}")
        await asyncio.sleep(30)


async def whale_tracker_loop():
    """Refresh whale signals on a configurable interval (default 30 min)."""
    interval = getattr(settings, "whale_refresh_minutes", 30) * 60
    while True:
        try:
            await whale_tracker.refresh()
        except Exception as e:
            logger.error(f"Whale tracker error: {e}")
        await asyncio.sleep(interval)


async def snapshot_loop():
    """Take portfolio snapshots every 60 seconds."""
    while True:
        try:
            prices = {
                ms.market_id: ms.current_price_yes
                for ms in (scanner.latest_signals if scanner else [])
            }
            if portfolio_tracker:
                await portfolio_tracker.take_snapshot(prices)
        except Exception as e:
            logger.error(f"Snapshot error: {e}")
        await asyncio.sleep(60)


async def daily_report_loop():
    """Generate a daily trade report once per day at 23:50 UTC and broadcast it."""
    global _last_daily_report
    last_report_date: Optional[str] = None
    while True:
        now = datetime.utcnow()
        # Trigger at 23:50 UTC (10 min before midnight) or immediately if missed today
        target_hour, target_minute = 23, 50
        if (
            now.hour == target_hour
            and now.minute >= target_minute
            and last_report_date != now.date().isoformat()
        ):
            try:
                report = await generate_daily_report(now)
                _last_daily_report = report
                last_report_date = now.date().isoformat()
                logger.info(f"Daily report generated: {report['total_trades']} trades, P&L ${report['total_pnl']:+.2f}")
                await broadcast_ws("daily_report", report)

                # Export confidence bucket metrics (calibration feedback loop)
                try:
                    metrics = await export_daily_metrics(now)
                    if metrics:
                        logger.info(f"Bucket metrics exported: brier_rolling={metrics.get('overall', {}).get('brier_score_rolling_200')}")
                except Exception as e:
                    logger.error(f"Metrics export error: {e}")

                # Store daily pattern summary for next session's memory injection
                try:
                    await session_memory.store_daily_patterns(report)
                except Exception as e:
                    logger.error(f"Session memory pattern store error: {e}")

                # Send Telegram daily summary
                if telegram:
                    try:
                        await telegram.notify_daily_summary(report)
                    except Exception as e:
                        logger.error(f"Telegram daily summary error: {e}")

                # Send to Claude for analysis (if API key configured)
                if settings.anthropic_api_key:
                    try:
                        review = await analyze_daily_report(report)
                        if review:
                            await broadcast_ws("claude_review", review)
                            logger.info("Claude review generated and broadcast")

                        # Run auto-improvement cycle with today's metrics as baseline
                        baseline = {
                            "brier_score": report.get("brier_score"),
                            "profit_factor": report.get("profit_factor"),
                            "win_rate": report.get("win_rate"),
                        }
                        await run_auto_improvement_cycle(live_baseline=baseline)
                    except Exception as e:
                        logger.error(f"Claude review error: {e}")
            except Exception as e:
                logger.error(f"Daily report error: {e}")
        await asyncio.sleep(60)


async def broadcast_ws(event_type: str, data: dict):
    """Broadcast event to all WebSocket clients (parallel, with timeout)."""
    message = json.dumps({"type": event_type, "data": data, "timestamp": datetime.utcnow().isoformat()})
    dead = set()

    async def _send(ws: WebSocket):
        try:
            await asyncio.wait_for(ws.send_text(message), timeout=2.0)
        except Exception:
            dead.add(ws)

    if ws_connections:
        await asyncio.gather(*[_send(ws) for ws in ws_connections], return_exceptions=True)
        ws_connections.difference_update(dead)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown."""
    global client, paper_engine, scanner, analyst, risk_manager, executor
    global portfolio_tracker, pipeline_task, snapshot_task, report_task, crypto_price_task, telegram, whale_task

    # Initialize database
    await init_db()
    _load_backtest_runs()

    # Load session memory (Brier trend, category stats, Ruflo patterns)
    try:
        await session_memory.load()
    except Exception as e:
        logger.warning(f"Session memory load failed (non-fatal): {e}")

    # Initialize components
    client = PolymarketClient(api_key=settings.polymarket_api_key)
    paper_engine = PaperTradingEngine(initial_balance=settings.initial_balance)
    await paper_engine.initialize()

    scanner = ScannerAgent(client)
    await scanner.initialize()
    analyst = AnalystAgent()
    risk_manager = RiskManager(paper_engine)
    executor = ExecutorAgent(client, paper_engine, scanner, analyst, risk_manager)
    portfolio_tracker = PortfolioTracker(paper_engine)

    # Initialize Telegram notifier if configured
    if settings.telegram_bot_token and settings.telegram_chat_id:
        telegram = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
        logger.info("Telegram notifications enabled")

    # Wire up WebSocket broadcasts + Telegram
    def on_activity(entry):
        asyncio.create_task(broadcast_ws("activity", entry))
        # Send Telegram alerts for key events
        if telegram:
            msg = entry.get("message", "")
            if "PAPER BUY:" in msg or "LIVE BUY:" in msg:
                asyncio.create_task(telegram.send(f"*TRADE*: {msg}"))
            elif "KILL SWITCH" in msg:
                asyncio.create_task(telegram.notify_halt(msg))

    executor.on_activity(on_activity)

    async def on_signals(signals):
        await broadcast_ws("signals", {
            "count": len(signals),
            "top": [s.model_dump(mode="json") for s in signals[:10]],
        })

    scanner.on_signals(on_signals)

    # Start pipeline in background
    if settings.trading_mode != TradingMode.HALTED:
        pipeline_task = asyncio.create_task(executor.start())
        snapshot_task = asyncio.create_task(snapshot_loop())
        report_task = asyncio.create_task(daily_report_loop())
        crypto_price_task = asyncio.create_task(crypto_price_loop())
        if getattr(settings, "whale_tracking_enabled", False):
            whale_task = asyncio.create_task(whale_tracker_loop())
            logger.info("Whale tracker started")
        logger.info(f"Pipeline started in {settings.trading_mode.value} mode")

    yield

    # Shutdown
    if pipeline_task:
        executor.stop()
        pipeline_task.cancel()
    if snapshot_task:
        snapshot_task.cancel()
    if report_task:
        report_task.cancel()
    if crypto_price_task:
        crypto_price_task.cancel()
    if whale_task:
        whale_task.cancel()
    if client:
        await client.close()

    logger.info("Shutdown complete")


app = FastAPI(
    title="Polymarket War Room",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# ---- REST Endpoints ----

@app.get("/api/status")
async def get_status():
    """System status overview."""
    prices = {ms.market_id: ms.current_price_yes for ms in (scanner.latest_signals if scanner else [])}
    return {
        "trading_mode": settings.trading_mode.value,
        "pipeline_running": executor.is_running if executor else False,
        "halted": risk_manager.is_halted if risk_manager else False,
        "halt_reason": risk_manager.halt_reason if risk_manager else "",
        "scan_count": scanner.scan_count if scanner else 0,
        "open_positions": paper_engine.open_trade_count if paper_engine else 0,
        "cash": paper_engine.cash if paper_engine else 0,
        "total_value": paper_engine.get_total_value(prices) if paper_engine else 0,
    }


@app.get("/api/portfolio")
async def get_portfolio():
    """Get current portfolio state with fresh prices for all open positions."""
    prices = {ms.market_id: ms.current_price_yes for ms in (scanner.latest_signals if scanner else [])}
    # Fetch fresh price from API for positions not covered by the last scanner run
    if paper_engine and client:
        for t in paper_engine.open_trades:
            if t.market_id not in prices:
                try:
                    market = await client.get_market(t.market_id)
                    if market:
                        prices[t.market_id] = market.outcome_yes_price
                    else:
                        prices[t.market_id] = t.entry_price
                except Exception:
                    prices[t.market_id] = t.entry_price
    portfolio = await portfolio_tracker.get_portfolio(prices)
    return portfolio.model_dump(mode="json")


@app.get("/api/signals")
async def get_signals(limit: int = Query(20, ge=1, le=100)):
    """Get latest scanner signals."""
    signals = scanner.latest_signals if scanner else []
    return [s.model_dump(mode="json") for s in signals[:limit]]


@app.get("/api/trade-signals")
async def get_trade_signals():
    """Get latest analyst trade signals."""
    signals = analyst.latest_signals if analyst else []
    return [s.model_dump(mode="json") for s in signals]


@app.get("/api/positions")
async def get_positions():
    """Get open positions."""
    if not paper_engine:
        return []
    trades = paper_engine.open_trades
    return [t.model_dump(mode="json") for t in trades]


@app.get("/api/trades")
async def get_trades(limit: int = 50, offset: int = 0, status: Optional[str] = None):
    """Get trade history."""
    trades = await portfolio_tracker.get_trade_history(limit=limit, offset=offset, status=status)
    return [t.model_dump(mode="json") for t in trades]


@app.get("/api/activity")
async def get_activity(limit: int = Query(50, ge=1, le=200)):
    """Get agent activity log."""
    log = executor.activity_log if executor else []
    return log[-limit:]


@app.get("/api/errors")
async def get_errors(limit: int = Query(50, ge=1, le=100)):
    """Get pipeline failure log with diagnostic context."""
    log = executor.error_log if executor else []
    return log[-limit:]


@app.get("/api/report/daily")
async def get_daily_report(date: Optional[str] = None):
    """
    Get the daily trade analysis report.
    Pass ?date=YYYY-MM-DD for a specific day, or leave blank for today.
    Returns the cached report if today's has already been generated, otherwise runs it now.
    """
    global _last_daily_report
    if date:
        try:
            target = datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return {"error": "Invalid date format. Use YYYY-MM-DD."}
        return await generate_daily_report(target)

    # Today: return cached report if available, else generate on demand
    today = datetime.utcnow().date().isoformat()
    if _last_daily_report and _last_daily_report.get("date") == today:
        return _last_daily_report

    report = await generate_daily_report()
    _last_daily_report = report
    return report


@app.get("/api/live-gate")
async def get_live_gate():
    """Return the status of the 3-gate live trading unlock system."""
    if not risk_manager:
        return {"error": "Risk manager not initialized"}
    return await risk_manager.get_live_gate_status()


@app.get("/api/reports")
async def list_reports():
    """List all saved daily report JSON files."""
    if not os.path.isdir(REPORTS_DIR):
        return []
    files = sorted(
        [f for f in os.listdir(REPORTS_DIR) if f.startswith("daily_") and f.endswith(".json")],
        reverse=True,
    )
    return [{"filename": f, "date": f.replace("daily_", "").replace(".json", "")} for f in files]


@app.get("/api/reports/{date}")
async def get_saved_report(date: str):
    """Get a saved daily report by date (YYYY-MM-DD)."""
    if not _DATE_RE.match(date):
        return JSONResponse(status_code=400, content={"error": "Invalid date format. Use YYYY-MM-DD."})
    filepath = os.path.realpath(os.path.join(REPORTS_DIR, f"daily_{date}.json"))
    if not filepath.startswith(os.path.realpath(REPORTS_DIR)):
        return JSONResponse(status_code=400, content={"error": "Invalid path"})
    if not os.path.isfile(filepath):
        return JSONResponse(status_code=404, content={"error": f"No report found for {date}"})
    with open(filepath) as f:
        return json.load(f)


@app.get("/api/reviews")
async def list_reviews():
    """List all saved Claude review JSON files."""
    if not os.path.isdir(REVIEWS_DIR):
        return []
    files = sorted(
        [f for f in os.listdir(REVIEWS_DIR) if f.startswith("claude_review_") and f.endswith(".json")],
        reverse=True,
    )
    return [{"filename": f, "date": f.replace("claude_review_", "").replace(".json", "")} for f in files]


@app.get("/api/reviews/{date}")
async def get_review(date: str):
    """Get a saved Claude review by date (YYYY-MM-DD)."""
    if not _DATE_RE.match(date):
        return JSONResponse(status_code=400, content={"error": "Invalid date format. Use YYYY-MM-DD."})
    filepath = os.path.realpath(os.path.join(REVIEWS_DIR, f"claude_review_{date}.json"))
    if not filepath.startswith(os.path.realpath(REVIEWS_DIR)):
        return JSONResponse(status_code=400, content={"error": "Invalid path"})
    if not os.path.isfile(filepath):
        return JSONResponse(status_code=404, content={"error": f"No review found for {date}"})
    with open(filepath) as f:
        return json.load(f)


@app.get("/api/backtest/strategies")
async def list_backtest_strategies():
    """List available backtest strategy names."""
    return _BACKTEST_STRATEGIES


@app.get("/api/backtest/runs")
async def list_backtest_runs():
    """List all backtest runs with status and summary metrics."""
    runs = list(_backtest_runs.values())
    runs.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return runs


@app.get("/api/backtest/runs/{run_id}")
async def get_backtest_run(run_id: str):
    """Get full result for a specific backtest run."""
    run = _backtest_runs.get(run_id)
    if not run:
        return JSONResponse(status_code=404, content={"error": f"Run {run_id!r} not found"})
    return run


@app.post("/api/backtest/run")
async def start_backtest_run(
    strategy: str = Body(...),
    days: int = Body(90),
    capital: float = Body(1000.0),
):
    """Queue a backtest run. Executes in background; poll /api/backtest/runs/{id} for status."""
    if strategy not in _BACKTEST_STRATEGIES:
        return JSONResponse(
            status_code=400,
            content={"error": f"Unknown strategy. Choose from: {_BACKTEST_STRATEGIES}"},
        )
    if not (7 <= days <= 365):
        return JSONResponse(status_code=400, content={"error": "days must be 7–365"})
    if not (100.0 <= capital <= 100000.0):
        return JSONResponse(status_code=400, content={"error": "capital must be 100–100000"})

    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + strategy
    run_record = {
        "run_id": run_id,
        "strategy": strategy,
        "days": days,
        "capital": capital,
        "status": "queued",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": None,
        "summary": None,
        "error": None,
    }
    _backtest_runs[run_id] = run_record
    _save_backtest_runs()

    asyncio.create_task(_run_backtest_task(run_id, strategy, days, capital))
    return {"run_id": run_id, "status": "queued"}


@app.post("/api/backtest/compare")
async def compare_backtest_runs(
    strategy_a: str = Body(...),
    strategy_b: str = Body(...),
    days: int = Body(90),
    capital: float = Body(1000.0),
):
    """Run two strategies over the same period and return delta metrics."""
    for s in (strategy_a, strategy_b):
        if s not in _BACKTEST_STRATEGIES:
            return JSONResponse(
                status_code=400,
                content={"error": f"Unknown strategy {s!r}. Choose from: {_BACKTEST_STRATEGIES}"},
            )

    run_id_a = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + f"_{strategy_a}_cmp"
    run_id_b = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + f"_{strategy_b}_cmp"

    for rid, strat in [(run_id_a, strategy_a), (run_id_b, strategy_b)]:
        _backtest_runs[rid] = {
            "run_id": rid,
            "strategy": strat,
            "days": days,
            "capital": capital,
            "status": "queued",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None,
            "summary": None,
            "error": None,
        }
    _save_backtest_runs()

    asyncio.create_task(_run_backtest_compare_task(run_id_a, run_id_b, strategy_a, strategy_b, days, capital))
    return {"run_id_a": run_id_a, "run_id_b": run_id_b, "status": "queued"}


async def _run_backtest_task(run_id: str, strategy: str, days: int, capital: float):
    """Background task: execute one backtest run and store result."""
    _backtest_runs[run_id]["status"] = "running"
    _save_backtest_runs()
    try:
        summary = await asyncio.get_event_loop().run_in_executor(
            None, _execute_backtest, strategy, days, capital
        )
        _backtest_runs[run_id].update({
            "status": "complete",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "summary": summary,
        })
    except Exception as e:
        logger.error(f"Backtest run {run_id} failed: {e}")
        _backtest_runs[run_id].update({
            "status": "failed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "error": str(e),
        })
    _save_backtest_runs()


async def _run_backtest_compare_task(
    run_id_a: str, run_id_b: str,
    strategy_a: str, strategy_b: str,
    days: int, capital: float
):
    """Background task: execute two backtest runs in parallel for comparison."""
    _backtest_runs[run_id_a]["status"] = "running"
    _backtest_runs[run_id_b]["status"] = "running"
    _save_backtest_runs()

    loop = asyncio.get_event_loop()
    results = await asyncio.gather(
        loop.run_in_executor(None, _execute_backtest, strategy_a, days, capital),
        loop.run_in_executor(None, _execute_backtest, strategy_b, days, capital),
        return_exceptions=True,
    )
    now = datetime.now(timezone.utc).isoformat()
    for run_id, result in zip([run_id_a, run_id_b], results):
        if isinstance(result, Exception):
            _backtest_runs[run_id].update({"status": "failed", "completed_at": now, "error": str(result)})
        else:
            _backtest_runs[run_id].update({"status": "complete", "completed_at": now, "summary": result})
    _save_backtest_runs()


def _execute_backtest(strategy: str, days: int, capital: float) -> dict:
    """Synchronous backtest execution (runs in thread pool)."""
    from datetime import timedelta
    from bot.backtest.engine import BacktestEngine
    from bot.backtest.metrics import MetricsCollector
    from bot.backtest.strategies import (
        CurrentStrategy, FixedStrategy, EdgeOnlyStrategy,
        MeanReversionBT, CategorySpecialistStrategy,
    )

    strategy_map = {
        "current": CurrentStrategy,
        "fixed": FixedStrategy,
        "edge_only": EdgeOnlyStrategy,
        "mean_reversion": MeanReversionBT,
        "category_specialist": CategorySpecialistStrategy,
    }

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)

    strat_cls = strategy_map[strategy]
    engine = BacktestEngine(
        strategy=strat_cls(),
        initial_capital=capital,
        max_position_pct=settings.max_position_pct,
        max_entry_price=settings.max_entry_price,
        start_date=start,
        end_date=end,
    )
    result = engine.run()
    m = MetricsCollector(result)

    return {
        "strategy": strategy,
        "days": days,
        "capital": capital,
        "total_trades": result.total_trades,
        "win_rate": round(m.win_rate(), 4),
        "roi": round(m.roi(), 4),
        "profit_factor": round(m.profit_factor(), 4),
        "sharpe": round(m.sharpe_ratio(), 4),
        "max_drawdown": round(m.max_drawdown(), 4),
        "total_pnl": round(result.final_capital - capital, 2),
        "final_capital": round(result.final_capital, 2),
        "brier_score": round(m.brier_score(), 4) if hasattr(m, "brier_score") else None,
    }


@app.get("/api/improvements")
async def get_auto_improvements():
    """Get the auto-improvement audit log (applied config changes)."""
    return list(reversed(load_audit_log()))


@app.get("/api/improvement-queue")
async def get_improvement_queue():
    """Get the pending improvement queue from Claude recommendations."""
    try:
        queue_file = os.path.join(
            os.path.dirname(__file__), "..", "data", "improvement_queue.json"
        )
        if os.path.isfile(queue_file):
            with open(queue_file) as f:
                queue = json.load(f)
            return list(reversed(queue))
    except Exception:
        pass
    return []


@app.get("/api/crypto-prices")
async def get_crypto_prices():
    """Current BTC/ETH/SOL spot prices used by the deadline scalper."""
    return crypto_price_cache.all_prices()


@app.get("/api/stats")
async def get_stats():
    """Get portfolio statistics."""
    stats = await portfolio_tracker.get_stats()
    return stats.model_dump(mode="json")


@app.get("/api/snapshots")
async def get_snapshots(hours: int = Query(24, ge=1, le=168)):
    """Get portfolio snapshots for charting."""
    snapshots = await portfolio_tracker.get_snapshots(hours=hours)
    return [s.model_dump(mode="json") for s in snapshots]


@app.get("/api/markets/{market_id}")
async def get_market(market_id: str):
    """Get single market detail."""
    market = await client.get_market(market_id)
    if not market:
        return {"error": "Market not found"}
    return market.model_dump(mode="json")


# ---- Trading Actions ----

@app.post("/api/scan")
async def force_scan():
    """Force an immediate market scan."""
    signals = await scanner.scan_once()
    return {"signals_count": len(signals)}


@app.post("/api/buy")
async def buy(market_id: str, direction: str, amount: float):
    """Place a manual buy order."""
    if not market_id or len(market_id) > 200:
        return JSONResponse(status_code=400, content={"error": "Invalid market_id"})
    if direction.upper() not in ("BUY_YES", "BUY_NO", "YES", "NO"):
        return JSONResponse(status_code=400, content={"error": "direction must be BUY_YES or BUY_NO"})
    if amount <= 0 or amount > 10000:
        return JSONResponse(status_code=400, content={"error": "amount must be between 0 and 10000"})
    result = await executor.manual_buy(market_id, direction, amount)
    if result:
        await broadcast_ws("trade", result)
        return result
    return {"error": "Trade failed"}


@app.post("/api/sell")
async def sell(trade_id: int):
    """Close a position."""
    result = await executor.manual_sell(trade_id)
    if result:
        await broadcast_ws("trade", result)
        return result
    return {"error": "Sell failed"}


@app.post("/api/halt")
async def halt_trading():
    """Engage kill switch."""
    await executor.halt()
    await broadcast_ws("status", {"halted": True, "reason": "Kill switch engaged"})
    return {"status": "halted"}


@app.post("/api/resume")
async def resume_trading():
    """Resume trading after halt."""
    global pipeline_task
    executor.resume()
    if not executor.is_running:
        pipeline_task = asyncio.create_task(executor.start())
    await broadcast_ws("status", {"halted": False})
    return {"status": "resumed"}


@app.post("/api/config")
async def update_config(key: str, value: str):
    """Update a runtime configuration value."""
    allowed_keys = {
        "scan_interval_seconds", "min_liquidity", "min_volume_24h",
        "max_spread", "min_ev_threshold",
    }
    if key not in allowed_keys:
        return {"error": f"Key '{key}' not configurable at runtime"}

    try:
        if key == "scan_interval_seconds":
            setattr(settings, key, int(value))
        else:
            setattr(settings, key, float(value))
        return {"status": "updated", "key": key, "value": value}
    except ValueError:
        return {"error": "Invalid value"}


# ---- WebSocket ----

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """WebSocket for real-time updates."""
    await ws.accept()
    ws_connections.add(ws)
    logger.info(f"WebSocket client connected ({len(ws_connections)} total)")

    try:
        # Send initial state
        prices = {ms.market_id: ms.current_price_yes for ms in (scanner.latest_signals if scanner else [])}
        portfolio = await portfolio_tracker.get_portfolio(prices)
        await ws.send_text(json.dumps({
            "type": "init",
            "data": {
                "portfolio": portfolio.model_dump(mode="json"),
                "status": {
                    "trading_mode": settings.trading_mode.value,
                    "pipeline_running": executor.is_running if executor else False,
                    "halted": risk_manager.is_halted if risk_manager else False,
                },
            },
            "timestamp": datetime.utcnow().isoformat(),
        }))

        # Keep alive and handle incoming messages
        while True:
            data = await ws.receive_text()
            msg = json.loads(data)

            if msg.get("type") == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
            elif msg.get("type") == "subscribe_signals":
                # Client wants signal updates
                signals = scanner.latest_signals if scanner else []
                await ws.send_text(json.dumps({
                    "type": "signals",
                    "data": [s.model_dump(mode="json") for s in signals[:20]],
                }))

    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
    finally:
        ws_connections.discard(ws)
        logger.info(f"WebSocket client disconnected ({len(ws_connections)} remaining)")
