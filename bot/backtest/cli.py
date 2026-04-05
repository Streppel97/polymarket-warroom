"""Phase 5: CLI interface for the backtesting engine.

Usage examples:
    python -m bot.backtest.cli collect --days 90
    python -m bot.backtest.cli run --strategy current --days 90
    python -m bot.backtest.cli run --strategy fixed --days 90
    python -m bot.backtest.cli compare --a current --b fixed --days 90
    python -m bot.backtest.cli sweep --strategy edge_only --param min_edge --values 0.03,0.05,0.08,0.10 --days 90
    python -m bot.backtest.cli replay --strategy fixed
    python -m bot.backtest.cli list
    python -m bot.backtest.cli walkforward --strategy edge_only --is-days 60 --oos-days 20
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sub-commands
# ---------------------------------------------------------------------------

async def cmd_collect(args):
    """Fetch historical data from Polymarket APIs."""
    from bot.backtest.collector import Collector, import_live_trades

    print(f"\nCollecting last {args.days} days of resolved markets...")
    print("(This may take several minutes due to API rate limiting)\n")

    async with Collector(days=args.days, max_markets=args.max_markets) as collector:
        summary = await collector.run()

    print("\nCollection complete:")
    print(f"  Markets fetched:       {summary.get('markets_fetched', 0)}")
    print(f"  Markets stored:        {summary.get('markets_stored', 0)}")
    print(f"  Price points stored:   {summary.get('price_points_stored', 0)}")
    print(f"  Skipped (no token):    {summary.get('skipped_no_token', 0)}")
    print(f"  Errors:                {summary.get('errors', 0)}")

    # Also import live trades
    print("\nImporting live trade history...")
    imported = await import_live_trades()
    print(f"  Live trades imported:  {imported}")

    # Show DB stats
    from bot.backtest.database import get_connection, count_markets, count_price_points
    conn = get_connection()
    total_markets = count_markets(conn)
    total_points = count_price_points(conn)
    conn.close()

    print(f"\nDatabase totals:")
    print(f"  Total markets:         {total_markets}")
    print(f"  Total price points:    {total_points}")

    # Show sample
    _show_sample()


def _show_sample():
    """Print a sample of collected markets."""
    from bot.backtest.database import get_connection, get_markets_with_history
    conn = get_connection()
    markets = get_markets_with_history(conn, min_points=5)
    conn.close()

    if not markets:
        print("\nNo markets with history found.")
        return

    print(f"\nSample markets ({min(5, len(markets))} of {len(markets)} with history):")
    print(f"  {'ID':12s}  {'Date':10s}  {'Out':3s}  {'#Pts':5s}  {'Vol':>10s}  Question")
    print(f"  {'─'*12}  {'─'*10}  {'─'*3}  {'─'*5}  {'─'*10}  {'─'*40}")
    for row in list(markets)[:5]:
        print(
            f"  {row['market_id'][:12]:12s}  "
            f"{(row['resolution_date'] or '')[:10]:10s}  "
            f"{(row['outcome'] or '?')[:3]:3s}  "
            f"{row['price_points']:5d}  "
            f"${row['volume']:>9,.0f}  "
            f"{row['question'][:60]}"
        )


def cmd_run(args):
    """Run a backtest with a single strategy."""
    from bot.backtest.engine import BacktestEngine
    from bot.backtest.reports import ReportGenerator
    from bot.backtest.strategies import get_strategy

    strategy_kwargs = {}
    if args.strategy == "edge_only" and args.min_edge:
        strategy_kwargs["min_edge"] = float(args.min_edge)

    strategy = get_strategy(args.strategy, **strategy_kwargs)

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)

    engine = BacktestEngine(
        strategy=strategy,
        initial_capital=args.capital,
        start_date=start,
        end_date=end,
        max_entry_price=args.max_entry_price,
        taker_fee=args.fee,
    )

    print(f"Running backtest: {strategy.name} over last {args.days} days...")
    result = engine.run()

    reporter = ReportGenerator(result)
    reporter.print_summary()

    if not args.no_save:
        paths = reporter.write_all()
        print("Reports saved:")
        for name, path in paths.items():
            print(f"  {name}: {path}")


def cmd_compare(args):
    """Run two strategies head to head on the same data."""
    from bot.backtest.engine import BacktestEngine
    from bot.backtest.metrics import compare_results
    from bot.backtest.reports import print_comparison, ReportGenerator
    from bot.backtest.strategies import get_strategy
    import time

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)

    def run_strategy(name: str):
        s = get_strategy(name)
        engine = BacktestEngine(
            strategy=s,
            initial_capital=args.capital,
            start_date=start,
            end_date=end,
            max_entry_price=args.max_entry_price,
            taker_fee=args.fee,
        )
        print(f"Running {name}...")
        return engine.run()

    result_a = run_strategy(args.a)
    result_b = run_strategy(args.b)

    # Print individual summaries
    ReportGenerator(result_a).print_summary()
    ReportGenerator(result_b).print_summary()

    # Print comparison
    comparison = compare_results(result_a, result_b)
    print_comparison(comparison)

    if not args.no_save:
        run_id = f"compare_{args.a}_vs_{args.b}_{int(datetime.now().timestamp())}"
        ReportGenerator(result_a, run_id=f"{run_id}_A").write_all()
        ReportGenerator(result_b, run_id=f"{run_id}_B").write_all()
        print(f"Reports saved with prefix: {run_id}")


def cmd_sweep(args):
    """Sweep a parameter across multiple values."""
    from bot.backtest.engine import BacktestEngine
    from bot.backtest.metrics import MetricsCollector
    from bot.backtest.strategies import get_strategy

    values = [float(v) for v in args.values.split(",")]
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)

    print(f"\nSweeping {args.param} in {values} for strategy {args.strategy}")
    print(f"{'─'*80}")
    print(f"  {'Value':>8}  {'Trades':>6}  {'WR':>6}  {'P&L':>8}  {'PF':>6}  "
          f"{'MDD':>6}  {'Brier':>7}")
    print(f"  {'─'*8}  {'─'*6}  {'─'*6}  {'─'*8}  {'─'*6}  {'─'*6}  {'─'*7}")

    results = []
    for val in values:
        kwargs = {args.param: val}
        try:
            strategy = get_strategy(args.strategy, **kwargs)
        except TypeError:
            # param not accepted by this strategy
            print(f"  {val:>8}  ERROR: {args.param} not valid for {args.strategy}")
            continue

        engine = BacktestEngine(
            strategy=strategy,
            initial_capital=args.capital,
            start_date=start,
            end_date=end,
            max_entry_price=args.max_entry_price,
        )
        result = engine.run()
        m = MetricsCollector(result)
        metrics = m.full_metrics()
        p = metrics["performance"]
        r = metrics["risk"]
        c = metrics["calibration"]

        print(
            f"  {val:8.4f}  "
            f"{metrics['trades']['total']:6d}  "
            f"{p['win_rate']:5.1%}  "
            f"${p['total_pnl']:+7.2f}  "
            f"{p['profit_factor'] or 'N/A':>6}  "
            f"{r['max_drawdown_pct']:5.1f}%  "
            f"{c['brier_score'] or 'N/A':>7}"
        )
        results.append((val, result))

    print(f"{'─'*80}\n")


def cmd_list(args):
    """List available strategies."""
    from bot.backtest.strategies import list_strategies, _REGISTRY

    print("\nAvailable strategies:")
    print(f"  {'Name':30s}  Description")
    print(f"  {'─'*30}  {'─'*40}")
    descriptions = {
        "current": "Current live strategy (control group, bugs included)",
        "fixed": "Post-calibration fixes (flat sizing, 0.70 cap, 0.75 entry cap)",
        "edge_only": "Trades only on price divergence > min_edge threshold",
        "mean_reversion_bt": "Bets on partial reversion after large 24h moves",
        "category_specialist": "Restricts to historically best-performing categories",
    }
    for name in list_strategies():
        print(f"  {name:30s}  {descriptions.get(name, '')}")
    print()


def cmd_replay(args):
    """Replay our actual live trades under a given strategy's rules."""
    from bot.backtest.database import get_connection
    from bot.backtest.strategies import get_strategy

    conn = get_connection()
    trades = conn.execute("""
        SELECT * FROM our_trades ORDER BY entry_time ASC
    """).fetchall()
    conn.close()

    if not trades:
        print("No live trades found in backtest DB. Run 'collect' first.")
        return

    strategy = get_strategy(args.strategy)

    print(f"\nReplaying {len(trades)} live trades under '{strategy.name}' strategy rules")
    print(f"{'─'*80}")

    total_pnl_actual = 0.0
    total_pnl_hypothetical = 0.0
    same_decision = 0
    different_decision = 0

    for row in trades:
        actual_pnl = row["pnl"] or 0.0
        total_pnl_actual += actual_pnl

        # Hypothetical: what if we'd used this strategy's sizing?
        conf = row["confidence"] or 0.65
        entry = row["entry_price"] or 0.5
        hyp_size = strategy.size_position(
            type("S", (), {
                "confidence": conf,
                "entry_price": entry,
                "target_exit_price": entry * 1.05,
                "stop_loss_price": entry * 0.97,
                "expected_value": 0.01,
            })(),
            1000.0, 1000.0,
        )

        actual_size = row["position_size"] or 10.0
        # Scale P&L by size ratio
        if actual_size > 0:
            hyp_pnl = actual_pnl * (hyp_size / actual_size)
        else:
            hyp_pnl = actual_pnl
        total_pnl_hypothetical += hyp_pnl

    print(f"  Actual P&L:       ${total_pnl_actual:+.2f}")
    print(f"  Hypothetical P&L: ${total_pnl_hypothetical:+.2f}")
    print(f"  Delta:            ${total_pnl_hypothetical - total_pnl_actual:+.2f}")
    print()


def cmd_walkforward(args):
    """Run walk-forward validation."""
    from bot.backtest.strategies import get_strategy
    from bot.backtest.walkforward import WalkForwardValidator

    end = datetime.now(timezone.utc)
    # Need enough data for at least 2 windows
    total_days = (args.is_days + args.oos_days) * 3
    start = end - timedelta(days=total_days)

    def factory():
        return get_strategy(args.strategy)

    validator = WalkForwardValidator(
        strategy_factory=factory,
        is_days=args.is_days,
        oos_days=args.oos_days,
        initial_capital=args.capital,
    )

    print(f"\nRunning walk-forward: {args.strategy}, "
          f"IS={args.is_days}d OOS={args.oos_days}d")
    report = validator.run(start, end)
    print(report.summary())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bot.backtest.cli",
        description="Polymarket backtesting engine CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # Shared arguments
    def add_common(p):
        p.add_argument("--days", type=int, default=90, help="Days of data (default: 90)")
        p.add_argument("--capital", type=float, default=1000.0, help="Starting capital (default: 1000)")
        p.add_argument("--max-entry-price", type=float, default=0.75)
        p.add_argument("--fee", type=float, default=0.0002, help="Taker fee (default: 0.0002)")
        p.add_argument("--no-save", action="store_true", help="Don't save report files")

    # collect
    p_collect = sub.add_parser("collect", help="Fetch historical data")
    p_collect.add_argument("--days", type=int, default=90)
    p_collect.add_argument("--max-markets", type=int, default=1000)

    # run
    p_run = sub.add_parser("run", help="Run a single strategy backtest")
    p_run.add_argument("--strategy", required=True, help="Strategy name")
    p_run.add_argument("--min-edge", type=float, help="Min edge (edge_only only)")
    add_common(p_run)

    # compare
    p_cmp = sub.add_parser("compare", help="Compare two strategies head to head")
    p_cmp.add_argument("--a", required=True, help="Strategy A name")
    p_cmp.add_argument("--b", required=True, help="Strategy B name")
    add_common(p_cmp)

    # sweep
    p_sweep = sub.add_parser("sweep", help="Sweep a parameter")
    p_sweep.add_argument("--strategy", required=True)
    p_sweep.add_argument("--param", required=True, help="Parameter name to sweep")
    p_sweep.add_argument("--values", required=True, help="Comma-separated values")
    add_common(p_sweep)

    # list
    sub.add_parser("list", help="List available strategies")

    # replay
    p_replay = sub.add_parser("replay", help="Replay live trades under a strategy")
    p_replay.add_argument("--strategy", default="fixed")

    # walkforward
    p_wf = sub.add_parser("walkforward", help="Walk-forward validation")
    p_wf.add_argument("--strategy", required=True)
    p_wf.add_argument("--is-days", type=int, default=60)
    p_wf.add_argument("--oos-days", type=int, default=20)
    p_wf.add_argument("--capital", type=float, default=1000.0)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    command_map = {
        "collect": lambda: asyncio.run(cmd_collect(args)),
        "run": lambda: cmd_run(args),
        "compare": lambda: cmd_compare(args),
        "sweep": lambda: cmd_sweep(args),
        "list": lambda: cmd_list(args),
        "replay": lambda: cmd_replay(args),
        "walkforward": lambda: cmd_walkforward(args),
    }

    fn = command_map.get(args.command)
    if fn:
        fn()
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
