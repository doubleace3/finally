"""SQLite access: connections, transactions, schema and seed data."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

USER_ID = "default"
STARTING_CASH = 10_000.0
DEFAULT_WATCHLIST = ["AAPL", "GOOGL", "MSFT", "AMZN", "TSLA", "NVDA", "META", "JPM", "V", "NFLX"]

_SCHEMA = Path(__file__).with_name("schema.sql")


def utc_now() -> str:
    """Current time as stored in the database. Fixed width, so it sorts as text."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a connection in autocommit mode and close it afterwards."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Hold the write lock from the first read, so read-check-write is atomic."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def init_db(path: Path) -> None:
    """Create missing tables, and seed the default user if there is none."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.executescript(_SCHEMA.read_text(encoding="utf-8"))
        with transaction(conn):
            if conn.execute("SELECT 1 FROM users_profile WHERE id = ?", (USER_ID,)).fetchone():
                return
            now = utc_now()
            conn.execute(
                "INSERT INTO users_profile (id, cash_balance, created_at) VALUES (?, ?, ?)",
                (USER_ID, STARTING_CASH, now),
            )
            conn.executemany(
                "INSERT INTO watchlist (user_id, ticker, added_at) VALUES (?, ?, ?)",
                [(USER_ID, ticker, now) for ticker in DEFAULT_WATCHLIST],
            )
