"""Tests for database initialization and transactions."""

import sqlite3

import pytest

from db import DEFAULT_WATCHLIST, connect, init_db, transaction


def test_seed_data(conn):
    assert conn.execute("SELECT id, cash_balance FROM users_profile").fetchall()[0][:] == (
        "default",
        10000.0,
    )
    rows = conn.execute("SELECT ticker FROM watchlist ORDER BY rowid")
    assert [row["ticker"] for row in rows] == DEFAULT_WATCHLIST


def test_reinitializing_keeps_user_data(db_path, conn):
    """An emptied watchlist is the user's choice and must not be seeded again."""
    conn.execute("DELETE FROM watchlist")
    conn.execute("UPDATE users_profile SET cash_balance = 5")
    init_db(db_path)
    assert conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0
    assert conn.execute("SELECT cash_balance FROM users_profile").fetchone()[0] == 5


def test_empty_file_is_initialized(tmp_path):
    path = tmp_path / "empty.db"
    path.touch()
    init_db(path)
    with connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 10


def test_transaction_rolls_back(conn):
    with pytest.raises(RuntimeError), transaction(conn):
        conn.execute("DELETE FROM watchlist")
        raise RuntimeError
    assert conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 10


def test_transaction_excludes_other_writers(db_path, conn):
    with transaction(conn), connect(db_path) as other:
        other.execute("PRAGMA busy_timeout = 0")
        with pytest.raises(sqlite3.OperationalError, match="locked"), transaction(other):
            pass
