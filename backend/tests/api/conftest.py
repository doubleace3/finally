"""Fixtures for API tests: a real app and database with controllable prices."""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.market import MarketDataSource, PriceCache
from db import connect, init_db


class FakeSource(MarketDataSource):
    """Prices every tracked ticker at $100, except UNPRICED, until told otherwise."""

    name = "fake"

    def __init__(self, cache: PriceCache) -> None:
        self.cache = cache
        self.tickers: list[str] = []

    async def start(self, tickers: list[str]) -> None:
        for ticker in tickers:
            await self.add_ticker(ticker)

    async def stop(self) -> None:
        pass

    async def add_ticker(self, ticker: str) -> None:
        self.tickers.append(ticker)
        if ticker != "UNPRICED":
            self.cache.update(ticker, 100.0)

    async def remove_ticker(self, ticker: str) -> None:
        self.tickers.remove(ticker)
        self.cache.remove(ticker)

    def get_tickers(self) -> list[str]:
        return list(self.tickers)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "data" / "test.db"
    init_db(path)
    return path


@pytest.fixture
def conn(db_path):
    with connect(db_path) as conn:
        yield conn


@pytest.fixture
def make_client(db_path):
    return lambda **kwargs: TestClient(create_app(db_path, FakeSource, **kwargs))


@pytest.fixture
def client(make_client):
    with make_client() as client:
        yield client


@pytest.fixture
def cache(client) -> PriceCache:
    return client.app.state.price_cache


@pytest.fixture
def source(client) -> FakeSource:
    return client.app.state.market_source


@pytest.fixture
def trade(client):
    def _trade(side: str, quantity: float, ticker: str = "AAPL"):
        return client.post(
            "/api/portfolio/trade", json={"ticker": ticker, "side": side, "quantity": quantity}
        )

    return _trade
