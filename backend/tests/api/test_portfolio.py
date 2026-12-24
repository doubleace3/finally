"""Tests for the portfolio endpoints. Every ticker starts at $100."""

import time

import pytest


def _portfolio(client) -> dict:
    return client.get("/api/portfolio").json()


def test_initial_portfolio(client):
    assert _portfolio(client) == {
        "cash_balance": 10000.0,
        "total_value": 10000.0,
        "unrealized_pnl": 0.0,
        "positions": [],
    }


def test_buy(client, trade, conn):
    response = trade("buy", 10, ticker=" aapl ")

    assert response.status_code == 200
    body = response.json()
    assert body["trade"].pop("id")
    assert body["trade"].pop("executed_at").endswith("Z")
    assert body["trade"] == {"ticker": "AAPL", "side": "buy", "quantity": 10.0, "price": 100.0}
    assert body["portfolio"] == _portfolio(client)
    assert body["portfolio"]["cash_balance"] == 9000.0
    assert body["portfolio"]["total_value"] == 10000.0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_valuation_follows_price(client, trade, cache):
    trade("buy", 10)
    cache.update("AAPL", 110.0)
    body = _portfolio(client)
    assert body["total_value"] == 10100.0
    assert body["unrealized_pnl"] == 100.0
    assert body["positions"] == [
        {
            "ticker": "AAPL",
            "quantity": 10.0,
            "avg_cost": 100.0,
            "current_price": 110.0,
            "market_value": 1100.0,
            "unrealized_pnl": 100.0,
            "unrealized_pnl_percent": 10.0,
        }
    ]


def test_average_cost(client, trade, cache):
    """Buys average, sells don't change the average, and a full sell resets it."""
    trade("buy", 10)
    cache.update("AAPL", 130.0)
    trade("buy", 20)
    assert _portfolio(client)["positions"][0]["avg_cost"] == 120.0

    cache.update("AAPL", 90.0)
    trade("sell", 5)  # At a loss
    position = _portfolio(client)["positions"][0]
    assert (position["quantity"], position["avg_cost"]) == (25.0, 120.0)
    assert position["unrealized_pnl"] == -750.0

    trade("sell", 25)
    assert _portfolio(client)["positions"] == []
    assert _portfolio(client)["cash_balance"] == 10000 - 1000 - 2600 + 450 + 2250

    trade("buy", 1)
    assert _portfolio(client)["positions"][0]["avg_cost"] == 90.0


def test_fractional_shares_close_exactly(client, trade):
    for _ in range(3):
        assert trade("buy", 0.1).status_code == 200
    assert trade("sell", 0.3).status_code == 200
    assert _portfolio(client)["positions"] == []
    assert _portfolio(client)["cash_balance"] == 10000.0


def test_can_spend_all_cash(client, trade):
    assert trade("buy", 100).status_code == 200
    assert _portfolio(client)["cash_balance"] == 0.0


@pytest.mark.parametrize(
    ("side", "quantity", "ticker", "detail"),
    [
        ("buy", 100.01, "AAPL", "Insufficient cash: need $10,001.00, have $10,000.00"),
        ("sell", 1, "AAPL", "Insufficient shares: tried to sell 1 AAPL, have 0"),
        ("buy", 0, "AAPL", "Quantity must be a positive number of at least 0.0001"),
        ("buy", -5, "AAPL", "Quantity must be a positive number of at least 0.0001"),
        ("buy", 0.00001, "AAPL", "Quantity must be a positive number of at least 0.0001"),
        ("buy", 1, "ZZZZ", "No price available for ZZZZ yet"),
        ("buy", 1, "A B", "Invalid ticker symbol: 'A B'"),
    ],
)
def test_rejected_trades(client, trade, conn, side, quantity, ticker, detail):
    response = trade(side, quantity, ticker)
    assert response.status_code == 400
    assert response.json() == {"detail": detail}
    assert _portfolio(client)["cash_balance"] == 10000.0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


@pytest.mark.parametrize("quantity", ["NaN", "Infinity", "1e999"])
def test_non_finite_quantity(client, quantity):
    """Python's JSON parser accepts these."""
    response = client.post(
        "/api/portfolio/trade",
        content=f'{{"ticker": "AAPL", "side": "buy", "quantity": {quantity}}}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400


def test_buy_too_small_to_cost_anything(trade, cache):
    cache.update("AAPL", 20.0)
    assert trade("buy", 0.0001).json() == {"detail": "Trade value is less than $0.01"}


def test_malformed_order(trade):
    assert trade("hold", 1).status_code == 422
    assert trade("buy", "many").status_code == 422


def test_unpriced_position_counts_at_cost(client, trade, cache):
    trade("buy", 10)
    cache.remove("AAPL")
    body = _portfolio(client)
    assert body["total_value"] == 10000.0
    assert body["unrealized_pnl"] == 0.0
    assert body["positions"][0]["quantity"] == 10.0
    assert body["positions"][0]["current_price"] is None
    assert body["positions"][0]["market_value"] is None


def test_portfolio_survives_restart(make_client, client, trade):
    trade("buy", 10)
    client.delete("/api/watchlist/AAPL")
    with make_client() as restarted:
        assert _portfolio(restarted) == _portfolio(client)
        assert "AAPL" in restarted.app.state.market_source.tickers


def test_history_starts_with_a_snapshot_and_grows_with_trades(client, trade, cache):
    client.get("/api/health")  # Let the startup task run
    assert [p["total_value"] for p in client.get("/api/portfolio/history").json()] == [10000.0]
    trade("buy", 10)
    cache.update("AAPL", 110.0)
    trade("sell", 10)
    history = client.get("/api/portfolio/history").json()
    assert [p["total_value"] for p in history] == [10000.0, 10000.0, 10100.0]
    assert set(history[0]) == {"recorded_at", "total_value"}


def test_periodic_snapshots(make_client):
    with make_client(snapshot_interval=0.01) as client:
        deadline = time.monotonic() + 5
        while len(client.get("/api/portfolio/history").json()) < 3:
            assert time.monotonic() < deadline


def test_history_is_downsampled(client, conn):
    conn.execute("DELETE FROM portfolio_snapshots")
    conn.executemany(
        "INSERT INTO portfolio_snapshots (id, total_value, recorded_at) VALUES (?, ?, ?)",
        [(str(i), i, f"2026-01-01T{i:06d}") for i in range(1234)],
    )
    values = [p["total_value"] for p in client.get("/api/portfolio/history").json()]
    assert len(values) == 500
    assert (values[0], values[-1]) == (0, 1233)
    assert {b - a for a, b in zip(values, values[1:])} == {2, 3}
