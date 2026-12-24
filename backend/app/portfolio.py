"""Portfolio valuation, trade execution and value history.

Functions take an open connection and don't touch the market data source, so
they can be used from routes, the chat flow and background tasks alike.
"""

from __future__ import annotations

import math
import sqlite3
import uuid

from app.market import PriceCache, normalize_ticker
from app.schemas import HistoryPoint, Portfolio, Position, Side, Trade
from db import USER_ID, transaction, utc_now

QUANTITY_EPSILON = 1e-9
MAX_HISTORY_POINTS = 500


class TradeError(ValueError):
    """A trade was rejected. The message is meant for the user."""


def get_portfolio(conn: sqlite3.Connection, cache: PriceCache) -> Portfolio:
    """Value the portfolio at current prices. Unpriced positions count at cost."""
    rows = conn.execute(
        "SELECT ticker, quantity, avg_cost FROM positions WHERE user_id = ? ORDER BY ticker",
        (USER_ID,),
    )
    cash = _get_cash(conn)
    total_value = cash
    unrealized_pnl = 0.0
    positions = []
    for row in rows:
        position = _value_position(row, cache.get_price(row["ticker"]))
        positions.append(position)
        if position.market_value is None:
            total_value += round(row["quantity"] * row["avg_cost"], 2)
        else:
            total_value += position.market_value
            unrealized_pnl += position.unrealized_pnl
    return Portfolio(
        cash_balance=cash,
        total_value=round(total_value, 2),
        unrealized_pnl=round(unrealized_pnl, 2),
        positions=positions,
    )


def execute_trade(
    conn: sqlite3.Connection, cache: PriceCache, ticker: str, side: Side, quantity: float
) -> Trade:
    """Fill a market order at the cached price and record a portfolio snapshot.

    Raises InvalidTickerError or TradeError, leaving the portfolio unchanged.
    """
    ticker = normalize_ticker(ticker)
    quantity = round(quantity, 4) if math.isfinite(quantity) else 0.0
    if quantity <= 0:
        raise TradeError("Quantity must be a positive number of at least 0.0001")
    price = cache.get_price(ticker)
    if price is None:
        raise TradeError(f"No price available for {ticker} yet")

    with transaction(conn):
        if side == "buy":
            _buy(conn, ticker, quantity, price)
        else:
            _sell(conn, ticker, quantity, price)
        trade = Trade(
            id=str(uuid.uuid4()),
            ticker=ticker,
            side=side,
            quantity=quantity,
            price=price,
            executed_at=utc_now(),
        )
        conn.execute(
            "INSERT INTO trades (id, user_id, ticker, side, quantity, price, executed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (trade.id, USER_ID, ticker, side, quantity, price, trade.executed_at),
        )
        record_snapshot(conn, cache)
    return trade


def record_snapshot(conn: sqlite3.Connection, cache: PriceCache) -> None:
    """Store the current total value for the P&L chart."""
    conn.execute(
        "INSERT INTO portfolio_snapshots (id, user_id, total_value, recorded_at)"
        " VALUES (?, ?, ?, ?)",
        (str(uuid.uuid4()), USER_ID, get_portfolio(conn, cache).total_value, utc_now()),
    )


def get_history(
    conn: sqlite3.Connection, max_points: int = MAX_HISTORY_POINTS
) -> list[HistoryPoint]:
    """Value snapshots, oldest first, sampled evenly and keeping both ends."""
    count = conn.execute(
        "SELECT COUNT(*) FROM portfolio_snapshots WHERE user_id = ?", (USER_ID,)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT recorded_at, total_value FROM portfolio_snapshots"
        " WHERE user_id = ? ORDER BY recorded_at, rowid",
        (USER_ID,),
    )
    if count > max_points:
        wanted = {round(i * (count - 1) / (max_points - 1)) for i in range(max_points)}
        rows = (row for i, row in enumerate(rows) if i in wanted)
    return [HistoryPoint(**dict(row)) for row in rows]


def _value_position(row: sqlite3.Row, price: float | None) -> Position:
    quantity, avg_cost = row["quantity"], row["avg_cost"]
    position = Position(ticker=row["ticker"], quantity=quantity, avg_cost=round(avg_cost, 4))
    if price is not None:
        cost = quantity * avg_cost
        position.current_price = price
        position.market_value = round(quantity * price, 2)
        position.unrealized_pnl = round(quantity * price - cost, 2)
        position.unrealized_pnl_percent = round((price / avg_cost - 1) * 100, 2)
    return position


def _get_cash(conn: sqlite3.Connection) -> float:
    return conn.execute(
        "SELECT cash_balance FROM users_profile WHERE id = ?", (USER_ID,)
    ).fetchone()["cash_balance"]


def _set_cash(conn: sqlite3.Connection, cash: float) -> None:
    conn.execute("UPDATE users_profile SET cash_balance = ? WHERE id = ?", (cash, USER_ID))


def _get_position(conn: sqlite3.Connection, ticker: str) -> tuple[float, float]:
    """Return (quantity, avg_cost), or zeros if there is no position."""
    row = conn.execute(
        "SELECT quantity, avg_cost FROM positions WHERE user_id = ? AND ticker = ?",
        (USER_ID, ticker),
    ).fetchone()
    return (row["quantity"], row["avg_cost"]) if row else (0.0, 0.0)


def _buy(conn: sqlite3.Connection, ticker: str, quantity: float, price: float) -> None:
    cash = _get_cash(conn)
    cost = round(quantity * price, 2)
    if cost > cash:
        raise TradeError(f"Insufficient cash: need ${cost:,.2f}, have ${cash:,.2f}")
    if cost == 0:
        raise TradeError("Trade value is less than $0.01")  # Would be free shares

    held, avg_cost = _get_position(conn, ticker)
    new_quantity = round(held + quantity, 4)
    new_avg_cost = (held * avg_cost + quantity * price) / (held + quantity)
    conn.execute(
        "INSERT INTO positions (user_id, ticker, quantity, avg_cost, updated_at)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (user_id, ticker) DO UPDATE SET quantity = excluded.quantity,"
        " avg_cost = excluded.avg_cost, updated_at = excluded.updated_at",
        (USER_ID, ticker, new_quantity, new_avg_cost, utc_now()),
    )
    _set_cash(conn, round(cash - cost, 2))


def _sell(conn: sqlite3.Connection, ticker: str, quantity: float, price: float) -> None:
    held, _ = _get_position(conn, ticker)
    if quantity > held + QUANTITY_EPSILON:
        raise TradeError(f"Insufficient shares: tried to sell {quantity:g} {ticker}, have {held:g}")

    remaining = round(held - quantity, 4)
    if remaining <= QUANTITY_EPSILON:
        conn.execute("DELETE FROM positions WHERE user_id = ? AND ticker = ?", (USER_ID, ticker))
    else:
        conn.execute(
            "UPDATE positions SET quantity = ?, updated_at = ? WHERE user_id = ? AND ticker = ?",
            (remaining, utc_now(), USER_ID, ticker),
        )
    _set_cash(conn, round(_get_cash(conn) + round(quantity * price, 2), 2))
