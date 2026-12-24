"""Tests for the watchlist and health endpoints."""

from app.main import create_app_from_env
from db import DEFAULT_WATCHLIST


def _tickers(client) -> list[str]:
    return [item["ticker"] for item in client.get("/api/watchlist").json()]


def test_default_watchlist(client, cache):
    cache.update("AAPL", 101.0)
    assert _tickers(client) == DEFAULT_WATCHLIST
    assert client.get("/api/watchlist").json()[0] == {
        "ticker": "AAPL",
        "price": 101.0,
        "previous_price": 100.0,
        "day_change_percent": 1.0,
        "direction": "up",
    }


def test_add(client, source):
    response = client.post("/api/watchlist", json={"ticker": " pypl "})
    assert response.status_code == 201
    assert response.json()["ticker"] == "PYPL"
    assert response.json()["price"] == 100.0
    assert _tickers(client)[-1] == "PYPL"

    assert client.post("/api/watchlist", json={"ticker": "PYPL"}).status_code == 200
    assert source.tickers.count("PYPL") == 1


def test_unpriced_ticker(client):
    client.post("/api/watchlist", json={"ticker": "UNPRICED"})
    assert client.get("/api/watchlist").json()[-1] == {
        "ticker": "UNPRICED",
        "price": None,
        "previous_price": None,
        "day_change_percent": None,
        "direction": None,
    }


def test_remove(client, source):
    response = client.delete("/api/watchlist/aapl")
    assert response.status_code == 204
    assert response.content == b""
    assert "AAPL" not in _tickers(client)
    assert "AAPL" not in source.tickers

    response = client.delete("/api/watchlist/AAPL")
    assert response.status_code == 404
    assert response.json() == {"detail": "AAPL is not on the watchlist"}


def test_invalid_ticker(client):
    assert client.post("/api/watchlist", json={"ticker": "A B"}).status_code == 400
    assert client.delete("/api/watchlist/A%20B").status_code == 400
    assert client.post("/api/watchlist", json={}).status_code == 422


def test_held_ticker_keeps_its_price_until_sold(client, trade, source):
    trade("buy", 10)
    client.delete("/api/watchlist/AAPL")
    assert "AAPL" in source.tickers

    trade("sell", 4)
    assert "AAPL" in source.tickers
    trade("sell", 6)
    assert "AAPL" not in source.tickers


def test_selling_a_watched_ticker_keeps_tracking_it(trade, source):
    trade("buy", 10)
    trade("sell", 10)
    assert "AAPL" in source.tickers


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok", "market_data": {"source": "fake"}}


def test_db_path_from_env(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.load_dotenv", lambda path: None)
    monkeypatch.setenv("MASSIVE_API_KEY", "")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "custom.db"))
    assert create_app_from_env().state.db_path == tmp_path / "custom.db"
    monkeypatch.setenv("DB_PATH", "")
    path = create_app_from_env().state.db_path
    assert path.parts[-2:] == ("db", "finally.db")
    assert path.parents[1].joinpath("planning").is_dir()
