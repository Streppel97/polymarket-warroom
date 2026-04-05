"""Backtest SQLite database — schema, init, and query helpers.

Database lives at data/backtest.db (separate from live warroom.db).
"""

import os
import sqlite3
from datetime import datetime
from typing import Optional

DB_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "backtest.db"
)


def get_connection() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Create all tables and indexes if they don't exist."""
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS markets (
            market_id       TEXT PRIMARY KEY,
            question        TEXT NOT NULL,
            category        TEXT DEFAULT '',
            outcome         TEXT,
            resolution_date TEXT,
            volume          REAL DEFAULT 0,
            liquidity       REAL DEFAULT 0,
            clob_token_yes  TEXT,
            clob_token_no   TEXT,
            created_at      TEXT DEFAULT (datetime('now')),
            fetched_at      TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS price_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id   TEXT NOT NULL,
            timestamp   TEXT NOT NULL,
            yes_price   REAL,
            no_price    REAL,
            volume_24h  REAL DEFAULT 0,
            spread      REAL DEFAULT 0,
            liquidity   REAL DEFAULT 0,
            FOREIGN KEY (market_id) REFERENCES markets(market_id),
            UNIQUE(market_id, timestamp)
        );

        CREATE TABLE IF NOT EXISTS our_trades (
            trade_id      INTEGER PRIMARY KEY,
            market_id     TEXT NOT NULL,
            direction     TEXT NOT NULL,
            entry_price   REAL,
            exit_price    REAL,
            entry_time    TEXT,
            exit_time     TEXT,
            position_size REAL,
            confidence    REAL,
            pnl           REAL,
            outcome       TEXT,
            strategy      TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS trades_historical (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id   TEXT NOT NULL,
            timestamp   TEXT NOT NULL,
            side        TEXT,
            price       REAL,
            size        REAL,
            FOREIGN KEY (market_id) REFERENCES markets(market_id)
        );

        CREATE INDEX IF NOT EXISTS idx_markets_resolution
            ON markets(resolution_date);
        CREATE INDEX IF NOT EXISTS idx_markets_category
            ON markets(category);
        CREATE INDEX IF NOT EXISTS idx_price_history_market
            ON price_history(market_id);
        CREATE INDEX IF NOT EXISTS idx_price_history_ts
            ON price_history(timestamp);
        CREATE INDEX IF NOT EXISTS idx_price_history_market_ts
            ON price_history(market_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_our_trades_market
            ON our_trades(market_id);
        CREATE INDEX IF NOT EXISTS idx_trades_hist_market
            ON trades_historical(market_id, timestamp);
    """)
    conn.commit()
    conn.close()


def upsert_market(conn: sqlite3.Connection, market: dict) -> None:
    conn.execute("""
        INSERT INTO markets
            (market_id, question, category, outcome, resolution_date,
             volume, liquidity, clob_token_yes, clob_token_no, fetched_at)
        VALUES (:market_id, :question, :category, :outcome, :resolution_date,
                :volume, :liquidity, :clob_token_yes, :clob_token_no, :fetched_at)
        ON CONFLICT(market_id) DO UPDATE SET
            outcome         = excluded.outcome,
            volume          = excluded.volume,
            liquidity       = excluded.liquidity,
            clob_token_yes  = excluded.clob_token_yes,
            clob_token_no   = excluded.clob_token_no,
            fetched_at      = excluded.fetched_at
    """, market)


def insert_price_points(
    conn: sqlite3.Connection,
    market_id: str,
    points: list[dict],
) -> int:
    """Bulk-insert price history points. Returns count inserted."""
    inserted = 0
    for pt in points:
        try:
            conn.execute("""
                INSERT OR IGNORE INTO price_history
                    (market_id, timestamp, yes_price, no_price,
                     volume_24h, spread, liquidity)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                market_id,
                pt["timestamp"],
                pt.get("yes_price"),
                pt.get("no_price"),
                pt.get("volume_24h", 0),
                pt.get("spread", 0),
                pt.get("liquidity", 0),
            ))
            inserted += conn.execute("SELECT changes()").fetchone()[0]
        except sqlite3.Error:
            pass
    return inserted


def count_markets(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0]


def count_price_points(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0]


def get_markets_with_history(conn: sqlite3.Connection, min_points: int = 5) -> list:
    return conn.execute("""
        SELECT m.*, COUNT(ph.id) AS price_points
        FROM markets m
        JOIN price_history ph ON ph.market_id = m.market_id
        GROUP BY m.market_id
        HAVING price_points >= ?
        ORDER BY m.resolution_date DESC
    """, (min_points,)).fetchall()


def get_price_history(
    conn: sqlite3.Connection,
    market_id: str,
    before: Optional[str] = None,
) -> list:
    """Return price history for a market, optionally capped at a timestamp."""
    if before:
        return conn.execute("""
            SELECT * FROM price_history
            WHERE market_id = ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """, (market_id, before)).fetchall()
    return conn.execute("""
        SELECT * FROM price_history
        WHERE market_id = ?
        ORDER BY timestamp ASC
    """, (market_id,)).fetchall()
