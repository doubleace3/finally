"""Tests for the SSE price stream."""

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI

from app.market.cache import PriceCache
from app.market.stream import _generate_events, create_stream_router


class FakeRequest:
    client = SimpleNamespace(host="test")

    def __init__(self) -> None:
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return self.disconnected


async def _next(events) -> str:
    return await asyncio.wait_for(anext(events), timeout=2)


def _payload(event: str) -> dict:
    assert event.startswith("data: ") and event.endswith("\n\n")
    return json.loads(event.removeprefix("data: "))


async def test_streams_all_prices_then_only_on_change():
    cache = PriceCache()
    cache.update("AAPL", 191.0, timestamp=1.5, reference_price=190.0)
    cache.update("V", 280.0)
    events = _generate_events(cache, FakeRequest(), interval=0.001)

    assert await _next(events) == "retry: 1000\n\n"
    first = _payload(await _next(events))
    assert set(first) == {"AAPL", "V"}
    assert first["AAPL"] == {
        "ticker": "AAPL",
        "price": 191.0,
        "previous_price": 191.0,
        "timestamp": 1.5,
        "reference_price": 190.0,
        "change": 0.0,
        "change_percent": 0.0,
        "direction": "flat",
        "day_change": 1.0,
        "day_change_percent": 0.5263,
    }

    pending = asyncio.ensure_future(anext(events))
    await asyncio.sleep(0.05)
    assert not pending.done()  # Nothing changed, nothing sent
    cache.update("AAPL", 192.0)
    assert _payload(await asyncio.wait_for(pending, 2))["AAPL"]["direction"] == "up"
    await events.aclose()


async def test_removed_tickers_disappear():
    cache = PriceCache()
    cache.update("AAPL", 190.0)
    events = _generate_events(cache, FakeRequest(), interval=0.001)
    await _next(events)
    await _next(events)

    cache.remove("AAPL")  # Even the last one
    assert _payload(await _next(events)) == {}
    await events.aclose()


async def test_stops_on_disconnect():
    request = FakeRequest()
    events = _generate_events(PriceCache(), request, interval=0.001)
    await _next(events)
    request.disconnected = True
    assert [event async for event in events] == []


def test_each_app_gets_its_own_route():
    """Building two routers must not register duplicate routes on either."""
    for _ in range(2):
        app = FastAPI()
        app.include_router(create_stream_router(PriceCache()))
        assert list(app.openapi()["paths"]) == ["/api/stream/prices"]
        assert len(create_stream_router(PriceCache()).routes) == 1
