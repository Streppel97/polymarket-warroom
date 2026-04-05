"""Telegram notifications via Bot API using httpx (no extra dependencies)."""

import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"


class TelegramNotifier:
    """Sends trading alerts to a Telegram chat via Bot API."""

    def __init__(self, bot_token: str, chat_id: str):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self._base_url = f"{TELEGRAM_API}/bot{bot_token}"

    async def send(self, message: str) -> bool:
        """Send a message. Returns True on success."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{self._base_url}/sendMessage",
                    json={
                        "chat_id": self.chat_id,
                        "text": message,
                        "parse_mode": "Markdown",
                        "disable_web_page_preview": True,
                    },
                )
                if resp.status_code != 200:
                    logger.error(f"Telegram send failed: {resp.status_code} {resp.text}")
                    return False
                return True
        except Exception as e:
            logger.error(f"Telegram send error: {e}")
            return False

    async def notify_trade(self, trade_data: dict):
        """Notify on trade execution."""
        direction = trade_data.get("direction", "?")
        market_id = trade_data.get("market_id", "?")
        price = trade_data.get("price", 0)
        amount = trade_data.get("amount", 0)
        strategy = trade_data.get("strategy", "?")

        msg = (
            f"*TRADE EXECUTED*\n"
            f"Direction: `{direction}`\n"
            f"Market: `{market_id}`\n"
            f"Price: {price:.4f}\n"
            f"Size: ${amount:.2f}\n"
            f"Strategy: {strategy}"
        )
        await self.send(msg)

    async def notify_stop_loss(self, trade_data: dict):
        """Notify on stop-loss hit."""
        trade_id = trade_data.get("trade_id", "?")
        pnl = trade_data.get("pnl", 0)
        exit_price = trade_data.get("exit_price", 0)

        msg = (
            f"*STOP-LOSS HIT*\n"
            f"Trade #{trade_id}\n"
            f"Exit: {exit_price:.4f}\n"
            f"P&L: ${pnl:+.2f}"
        )
        await self.send(msg)

    async def notify_take_profit(self, trade_data: dict):
        """Notify on take-profit hit."""
        trade_id = trade_data.get("trade_id", "?")
        pnl = trade_data.get("pnl", 0)
        exit_price = trade_data.get("exit_price", 0)

        msg = (
            f"*TAKE-PROFIT HIT*\n"
            f"Trade #{trade_id}\n"
            f"Exit: {exit_price:.4f}\n"
            f"P&L: ${pnl:+.2f}"
        )
        await self.send(msg)

    async def notify_halt(self, reason: str):
        """Notify on trading halt (circuit breaker)."""
        msg = f"*TRADING HALTED*\nReason: {reason}"
        await self.send(msg)

    async def notify_daily_summary(self, report: dict):
        """Send daily report summary."""
        date = report.get("date", "?")
        total_trades = report.get("total_trades", 0)
        total_pnl = report.get("total_pnl", 0)
        win_rate = report.get("win_rate", 0)
        wins = report.get("wins", 0)
        losses = report.get("losses", 0)
        brier = report.get("brier_score")

        lines = [
            f"*DAILY REPORT — {date}*",
            f"Trades: {total_trades} ({wins}W / {losses}L)",
            f"Win rate: {win_rate:.0%}",
            f"P&L: ${total_pnl:+.2f}",
        ]

        if brier is not None:
            lines.append(f"Brier score: {brier:.4f}")

        # Strategy breakdown
        breakdown = report.get("strategy_breakdown", {})
        if breakdown:
            lines.append("\n*Strategy Breakdown:*")
            for strat, data in breakdown.items():
                lines.append(
                    f"  {strat}: {data['trades']}T, "
                    f"{data['win_rate']:.0%} WR, "
                    f"${data['total_pnl']:+.2f}"
                )

        # Top recommendations
        recs = report.get("recommendations", [])
        if recs:
            lines.append(f"\n*Top Recommendation:*\n{recs[0]}")

        await self.send("\n".join(lines))
