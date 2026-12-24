"""Watchlist storage, and which tickers the market data source must track."""

from __future__ import annotations

import sqlite3

from app.market import MarketDataSource, PriceCache, normalize_ticker
from app.schemas import WatchlistItem
from db import USER_ID, utc_now


def get_watchlist(conn: sqlite3.Connection, cache: PriceCache) -> list[WatchlistItem]:
    """Watched tickers in the order they were added, with their latest prices."""
    rows = conn.execute(
        "SELECT ticker FROM watchlist WHERE user_id = ? ORDER BY added_at, rowid", (USER_ID,)
    )
    return [get_item(cache, row["ticker"]) for row in rows]


def get_item(cache: PriceCache, ticker: str) -> WatchlistItem:
    update = cache.get(ticker)
    if update is None:
        return WatchlistItem(ticker=ticker)
    return WatchlistItem(
        ticker=ticker,
        price=update.price,
        previous_price=update.previous_price,
        day_change_percent=update.day_change_percent,
        direction=update.direction,
    )


async def add_ticker(conn: sqlite3.Connection, source: MarketDataSource, ticker: str) -> bool:
    """Watch a ticker. Returns False if it was already on the watchlist."""
    ticker = normalize_ticker(ticker)
    cursor = conn.execute(
        "INSERT INTO watchlist (user_id, ticker, added_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        (USER_ID, ticker, utc_now()),
    )
    await sync_tracked_ticker(conn, source, ticker)
    return cursor.rowcount > 0


async def remove_ticker(conn: sqlite3.Connection, source: MarketDataSource, ticker: str) -> bool:
    """Stop watching a ticker. Returns False if it wasn't on the watchlist."""
    ticker = normalize_ticker(ticker)
    cursor = conn.execute(
        "DELETE FROM watchlist WHERE user_id = ? AND ticker = ?", (USER_ID, ticker)
    )
    await sync_tracked_ticker(conn, source, ticker)
    return cursor.rowcount > 0


def get_tracked_tickers(conn: sqlite3.Connection) -> list[str]:
    """Tickers that need prices: the watchlist plus all open positions."""
    rows = conn.execute(
        "SELECT ticker FROM watchlist WHERE user_id = ?"
        " UNION SELECT ticker FROM positions WHERE user_id = ? ORDER BY ticker",
        (USER_ID, USER_ID),
    )
    return [row["ticker"] for row in rows]


async def sync_tracked_ticker(
    conn: sqlite3.Connection, source: MarketDataSource, ticker: str
) -> None:
    """Start or stop pricing a ticker. Call after any watchlist or position change."""
    wanted = ticker in get_tracked_tickers(conn)
    tracked = ticker in source.get_tickers()
    if wanted and not tracked:
        await source.add_ticker(ticker)
    elif tracked and not wanted:
        await source.remove_ticker(ticker)
