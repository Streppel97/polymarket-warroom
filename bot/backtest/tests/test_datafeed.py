"""Tests for DataFeed — no-future-leakage assertions."""

import pytest
import sqlite3
import os
import tempfile
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from bot.backtest.models import MarketSnapshot, PricePoint


class TestMarketSnapshotLeakageGuard:
    def test_future_price_in_history_raises(self):
        now = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        future = now + timedelta(hours=1)
        with pytest.raises(AssertionError, match="LEAKAGE"):
            MarketSnapshot(
                market_id="m1",
                question="Test?",
                category="test",
                current_price_yes=0.5,
                current_price_no=0.5,
                volume_24h=0,
                liquidity=0,
                spread=0.02,
                days_to_resolution=1.0,
                current_time=now,
                price_history=[
                    PricePoint(timestamp=future, yes_price=0.6, no_price=0.4),
                ],
            )

    def test_valid_history_no_error(self):
        now = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        past = now - timedelta(hours=1)
        snapshot = MarketSnapshot(
            market_id="m1",
            question="Test?",
            category="test",
            current_price_yes=0.5,
            current_price_no=0.5,
            volume_24h=0,
            liquidity=0,
            spread=0.02,
            days_to_resolution=1.0,
            current_time=now,
            price_history=[
                PricePoint(timestamp=past, yes_price=0.48, no_price=0.52),
                PricePoint(timestamp=now, yes_price=0.5, no_price=0.5),
            ],
        )
        assert snapshot is not None

    def test_outcome_not_exposed(self):
        now = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        snapshot = MarketSnapshot(
            market_id="m1",
            question="Test?",
            category="test",
            current_price_yes=0.5,
            current_price_no=0.5,
            volume_24h=0,
            liquidity=0,
            spread=0.02,
            days_to_resolution=5.0,
            current_time=now,
            price_history=[],
            _outcome="YES",
        )
        # outcome is stored in _outcome (private), not directly accessible
        # Strategies should never know the outcome
        assert not hasattr(snapshot, "outcome")
        assert snapshot._outcome == "YES"  # Only accessible internally

    def test_price_changes_computed_correctly(self):
        now = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        history = [
            PricePoint(
                timestamp=now - timedelta(hours=25),
                yes_price=0.40, no_price=0.60,
            ),
            PricePoint(
                timestamp=now - timedelta(hours=7),
                yes_price=0.45, no_price=0.55,
            ),
            PricePoint(
                timestamp=now - timedelta(hours=2),
                yes_price=0.48, no_price=0.52,
            ),
            PricePoint(
                timestamp=now,
                yes_price=0.50, no_price=0.50,
            ),
        ]
        snapshot = MarketSnapshot(
            market_id="m1",
            question="Test?",
            category="test",
            current_price_yes=0.50,
            current_price_no=0.50,
            volume_24h=1000,
            liquidity=50000,
            spread=0.02,
            days_to_resolution=2.0,
            current_time=now,
            price_history=history,
        )
        # 1h change: from 0.48 (2h ago) to 0.50 = +4.17%
        assert snapshot.price_change_1h == pytest.approx(0.0417, abs=0.01)
        # 6h change: from 0.45 (7h ago) to 0.50 = +11.1%
        assert snapshot.price_change_6h == pytest.approx(0.111, abs=0.01)
        # 24h change: from 0.40 (25h ago) to 0.50 = +25%
        assert snapshot.price_change_24h == pytest.approx(0.25, abs=0.01)


class TestDataFeedDatabase:
    """Integration tests for DataFeed using a temporary SQLite DB."""

    @pytest.fixture
    def temp_db(self, tmp_path):
        """Create a temporary backtest DB with test data."""
        db_path = str(tmp_path / "test_backtest.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE markets (
                market_id TEXT PRIMARY KEY, question TEXT, category TEXT,
                outcome TEXT, resolution_date TEXT, volume REAL, liquidity REAL,
                clob_token_yes TEXT, clob_token_no TEXT, created_at TEXT, fetched_at TEXT
            );
            CREATE TABLE price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT, timestamp TEXT, yes_price REAL, no_price REAL,
                volume_24h REAL, spread REAL, liquidity REAL,
                UNIQUE(market_id, timestamp)
            );
            CREATE TABLE our_trades (
                trade_id INTEGER PRIMARY KEY, market_id TEXT, direction TEXT,
                entry_price REAL, exit_price REAL, entry_time TEXT, exit_time TEXT,
                position_size REAL, confidence REAL, pnl REAL, outcome TEXT, strategy TEXT
            );
            CREATE TABLE trades_historical (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT, timestamp TEXT, side TEXT, price REAL, size REAL
            );
        """)

        # Insert 2 markets
        now = datetime(2024, 3, 1, tzinfo=timezone.utc)
        conn.execute("""
            INSERT INTO markets VALUES
            ('m1', 'Will BTC reach $50K?', 'crypto', 'YES', '2024-03-15',
             100000, 50000, 'tok1', 'tok2', '2024-01-01', '2024-01-01')
        """)
        conn.execute("""
            INSERT INTO markets VALUES
            ('m2', 'Will ETH flip BTC?', 'crypto', 'NO', '2024-03-10',
             50000, 20000, 'tok3', 'tok4', '2024-01-01', '2024-01-01')
        """)

        # Insert 10 hourly price points for each market
        for i in range(10):
            ts = (now + timedelta(hours=i)).isoformat()
            conn.execute(
                "INSERT INTO price_history VALUES (NULL, 'm1', ?, ?, ?, 1000, 0.02, 50000)",
                (ts, 0.45 + i * 0.01, 0.55 - i * 0.01)
            )
            conn.execute(
                "INSERT INTO price_history VALUES (NULL, 'm2', ?, ?, ?, 500, 0.03, 20000)",
                (ts, 0.30 + i * 0.005, 0.70 - i * 0.005)
            )

        conn.commit()
        conn.close()
        return db_path

    def test_datafeed_produces_snapshots(self, temp_db):
        """DataFeed should yield snapshots from temp DB."""
        from bot.backtest.database import DB_PATH
        import bot.backtest.database as db_module

        original_path = db_module.DB_PATH
        try:
            db_module.DB_PATH = temp_db
            from bot.backtest.engine import DataFeed

            feed = DataFeed()
            batches = list(feed.iter_snapshots())

            assert len(batches) > 0
            # Each batch has (timestamp, snapshots)
            for ts, snapshots in batches:
                assert isinstance(ts, datetime)
                assert len(snapshots) > 0
                for snap in snapshots:
                    assert isinstance(snap, MarketSnapshot)
                    # Verify no leakage
                    for pt in snap.price_history:
                        assert pt.timestamp <= snap.current_time
        finally:
            db_module.DB_PATH = original_path

    def test_snapshots_have_no_outcome(self, temp_db):
        """Snapshots should hide the outcome from strategies."""
        from bot.backtest.database import DB_PATH
        import bot.backtest.database as db_module

        original_path = db_module.DB_PATH
        try:
            db_module.DB_PATH = temp_db
            from bot.backtest.engine import DataFeed

            feed = DataFeed()
            for ts, snapshots in feed.iter_snapshots():
                for snap in snapshots:
                    # outcome is stored internally only
                    assert not hasattr(snap, "outcome")
        finally:
            db_module.DB_PATH = original_path
