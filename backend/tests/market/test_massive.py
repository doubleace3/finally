"""Tests for MassiveDataSource.

Responses are built with the library's own models from documented JSON, never
MagicMock: a mock invents attributes and hides parsing bugs.
"""

import asyncio
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from massive import RESTClient
from massive.exceptions import BadResponse
from massive.rest.models import GroupedDailyAgg, TickerSnapshot

from app.market.cache import PriceCache
from app.market.massive_client import MassiveDataSource, _parse_snapshot

NOT_AUTHORIZED = BadResponse('{"status":"NOT_AUTHORIZED","message":"Please upgrade your plan"}')
RATE_LIMITED = BadResponse('{"status":"ERROR","error":"exceeded the maximum requests per minute"}')

THURSDAY = date(2026, 11, 19)
FRIDAY = date(2026, 11, 20)
MONDAY = date(2026, 11, 23)


def _snapshot(ticker: str = "AAPL", price: float = 190.50, **overrides) -> TickerSnapshot:
    """Build a snapshot as the API returns it. Pass a key as None to omit it."""
    data = {
        "ticker": ticker,
        "updated": 1605192894630916600,
        "day": {"o": 188.0, "h": 191.0, "l": 187.0, "c": 190.25, "v": 37216},
        "prevDay": {"o": 187.0, "h": 189.0, "l": 186.0, "c": 188.00, "v": 292738},
        "min": {"o": 190.0, "h": 190.5, "l": 190.0, "c": 190.40, "t": 1684428600000},
        "lastTrade": {"p": price, "s": 100, "t": 1707580800500000000, "x": 4},
        **overrides,
    }
    return TickerSnapshot.from_dict({k: v for k, v in data.items() if v is not None})


def _bars(**closes: float) -> list[GroupedDailyAgg]:
    return [
        GroupedDailyAgg.from_dict({"T": ticker, "c": close, "t": 1605042000000})
        for ticker, close in closes.items()
    ]


def _source(
    cache: PriceCache, tickers: list[str], client: MagicMock, mode: str = "auto"
) -> MassiveDataSource:
    """A source that is ready to poll, without a background task."""
    source = MassiveDataSource(api_key="test-key", price_cache=cache, mode=mode)
    source._tickers = tickers
    source._client = client
    return source


def _eod_client(sessions: dict[date, list[GroupedDailyAgg]]) -> MagicMock:
    """A free-plan client: no snapshots, daily bars only for the given sessions."""
    client = MagicMock()
    client.get_snapshot_all.side_effect = NOT_AUTHORIZED
    client.get_grouped_daily_aggs.side_effect = lambda day, adjusted: sessions.get(
        date.fromisoformat(day), []
    )
    return client


@pytest.fixture
def monday():
    with patch("app.market.massive_client._market_date", return_value=MONDAY):
        yield


class TestParseSnapshot:
    """Tests for snapshot parsing."""

    def test_full_snapshot(self):
        """Uses the last trade, converts ns to seconds, and takes the previous close."""
        assert _parse_snapshot(_snapshot()) == ("AAPL", 190.50, 1707580800.5, 188.00)

    @pytest.mark.parametrize(
        ("missing", "expected"),
        [
            (["lastTrade"], 190.40),
            (["lastTrade", "min"], 190.25),
            (["lastTrade", "min", "day"], 188.00),
        ],
    )
    def test_price_fallbacks(self, missing, expected):
        parsed = _parse_snapshot(_snapshot(**dict.fromkeys(missing)))
        assert parsed[1] == expected
        assert parsed[2] == pytest.approx(1605192894.63)  # Falls back to `updated`

    def test_zero_prices_after_daily_reset(self):
        """Zeroed fields are treated as missing."""
        snap = _snapshot(lastTrade={"p": 0, "t": 0}, min={"c": 0}, day={"c": 0})
        assert _parse_snapshot(snap)[1] == 188.00

    def test_missing_previous_close(self):
        assert _parse_snapshot(_snapshot(prevDay=None))[3] is None

    def test_no_price_at_all(self):
        snap = _snapshot(lastTrade=None, min=None, day=None, prevDay=None)
        assert _parse_snapshot(snap) is None


class TestSnapshotMode:
    """Tests for polling with snapshot access."""

    async def test_poll_updates_cache(self):
        cache = PriceCache()
        client = MagicMock()
        client.get_snapshot_all.return_value = [_snapshot("AAPL", 190.50), _snapshot("V", 280.25)]
        source = _source(cache, ["AAPL", "V"], client)

        assert await source._poll_once()

        assert cache.get_price("AAPL") == 190.50
        assert cache.get_price("V") == 280.25
        assert cache.get("AAPL").reference_price == 188.00
        assert cache.get("AAPL").timestamp == 1707580800.5
        assert client.get_snapshot_all.call_args.kwargs["tickers"] == ["AAPL", "V"]

    async def test_request_url(self):
        """Test the URL built by the real client, which a mocked client can't check."""
        client = RESTClient(api_key="test-key")
        response = MagicMock(status=200, data=b'{"tickers": []}')
        with patch.object(client.client, "request", return_value=response) as request:
            assert await _source(PriceCache(), ["AAPL", "V"], client)._poll_once()

        url = request.call_args.args[1]
        assert url.endswith("/v2/snapshot/locale/us/markets/stocks/tickers")
        assert request.call_args.kwargs["fields"]["tickers"] == "AAPL,V"

    async def test_unusable_snapshot_skipped(self):
        cache = PriceCache()
        client = MagicMock()
        bad = _snapshot("BAD", lastTrade=None, min=None, day=None, prevDay=None)
        client.get_snapshot_all.return_value = [bad, _snapshot("AAPL")]
        source = _source(cache, ["AAPL", "BAD"], client)

        await source._poll_once()

        assert cache.get_price("AAPL") == 190.50
        assert "BAD" not in cache

    async def test_ticker_removed_during_request_is_not_resurrected(self):
        cache = PriceCache()
        source = _source(cache, ["AAPL", "V"], MagicMock())

        async def remove_then_respond(*args):
            await source.remove_ticker("V")
            return [_snapshot("AAPL"), _snapshot("V")]

        with patch.object(source, "_call", side_effect=remove_then_respond):
            await source._poll_once()

        assert "AAPL" in cache
        assert "V" not in cache

    async def test_no_tickers_skips_request(self):
        """An empty ticker list would fetch the whole market."""
        client = MagicMock()
        await _source(PriceCache(), [], client)._poll_once()
        client.get_snapshot_all.assert_not_called()

    async def test_failure_keeps_last_price_and_recovers(self):
        cache = PriceCache()
        client = MagicMock()
        client.get_snapshot_all.side_effect = [
            [_snapshot("AAPL", 190.50)],
            ConnectionError("network down"),
            [_snapshot("AAPL", 191.00)],
        ]
        source = _source(cache, ["AAPL"], client)

        assert await source._poll_once()
        assert not await source._poll_once()
        assert cache.get_price("AAPL") == 190.50
        assert source.status()["last_poll_ok"] is False
        assert "network down" in source.status()["last_error"]

        assert await source._poll_once()
        assert cache.get_price("AAPL") == 191.00
        assert source.status()["last_poll_ok"] is True
        assert source.status()["last_error"] is None

    @pytest.mark.parametrize(
        ("mode", "interval", "expected"),
        [
            ("snapshot", 15.0, [15, 30, 60, 120, 240, 300, 300]),
            ("snapshot", 600.0, [600, 600, 600]),  # Never faster than configured
            ("eod", 15.0, [3600, 60, 120, 240, 300, 300]),
        ],
    )
    def test_backoff(self, mode, interval, expected):
        source = MassiveDataSource("test-key", PriceCache(), poll_interval=interval, mode=mode)
        delays = []
        for failures in range(len(expected)):
            source._failures = failures
            delays.append(source._next_delay())
        assert delays == expected


class TestModeSelection:
    """Tests for choosing between snapshot and end-of-day mode."""

    async def test_auto_switches_to_eod_when_not_authorized(self, monday):
        cache = PriceCache()
        client = _eod_client({FRIDAY: _bars(AAPL=190.0), THURSDAY: _bars(AAPL=185.0)})
        source = _source(cache, ["AAPL"], client)

        assert await source._poll_once()
        await source._poll_once()

        assert source.status()["mode"] == "eod"
        assert cache.get_price("AAPL") == 190.0
        assert client.get_snapshot_all.call_count == 1  # The switch is permanent

    @pytest.mark.parametrize(
        "error", [RATE_LIMITED, BadResponse("<html>oops</html>"), ConnectionError()]
    )
    async def test_auto_does_not_switch_on_other_errors(self, error):
        client = MagicMock()
        client.get_snapshot_all.side_effect = error
        source = _source(PriceCache(), ["AAPL"], client)

        assert not await source._poll_once()
        assert source.status()["mode"] == "snapshot"

    async def test_forced_snapshot_mode_never_switches(self):
        client = _eod_client({})
        source = _source(PriceCache(), ["AAPL"], client, mode="snapshot")

        assert not await source._poll_once()
        assert source.status()["mode"] == "snapshot"

    def test_invalid_mode_rejected(self):
        with pytest.raises(ValueError):
            MassiveDataSource("test-key", PriceCache(), mode="bogus")


class TestEodMode:
    """Tests for the end-of-day fallback."""

    async def test_walks_back_to_published_sessions(self, monday):
        """Monday isn't published: use Friday, with Thursday as the baseline."""
        cache = PriceCache()
        client = _eod_client({FRIDAY: _bars(AAPL=190.0), THURSDAY: _bars(AAPL=185.0)})
        source = _source(cache, ["AAPL", "ZZZZ"], client, mode="eod")

        assert await source._poll_once()

        update = cache.get("AAPL")
        assert (update.price, update.reference_price) == (190.0, 185.0)
        assert update.timestamp == 1605042000.0  # ms → s
        assert "ZZZZ" not in cache  # Unknown tickers stay unpriced
        days = [call.args[0] for call in client.get_grouped_daily_aggs.call_args_list]
        assert days == ["2026-11-23", "2026-11-20", "2026-11-19"]  # No weekend calls

    async def test_unauthorized_session_is_skipped(self, monday):
        """Some plans refuse today's session instead of returning nothing."""
        sessions = {"2026-11-20": _bars(AAPL=190.0), "2026-11-19": _bars(AAPL=185.0)}

        def fetch(day, adjusted):
            if day not in sessions:
                raise NOT_AUTHORIZED
            return sessions[day]

        cache = PriceCache()
        client = MagicMock()
        client.get_grouped_daily_aggs.side_effect = fetch

        assert await _source(cache, ["AAPL"], client, mode="eod")._poll_once()
        assert cache.get_price("AAPL") == 190.0

    async def test_no_published_session_is_a_failure(self, monday):
        source = _source(PriceCache(), ["AAPL"], _eod_client({}), mode="eod")
        assert not await source._poll_once()

    async def test_refresh_does_not_refetch_prior_session(self, monday):
        client = _eod_client({FRIDAY: _bars(AAPL=190.0), THURSDAY: _bars(AAPL=185.0)})
        source = _source(PriceCache(), ["AAPL"], client, mode="eod")

        await source._poll_once()
        client.get_grouped_daily_aggs.reset_mock()
        await source._poll_once()

        assert client.get_grouped_daily_aggs.call_count == 2  # Monday, Friday

    async def test_added_ticker_priced_without_a_request(self, monday):
        cache = PriceCache()
        client = _eod_client({FRIDAY: _bars(AAPL=190.0, V=280.0), THURSDAY: _bars(AAPL=185.0)})
        source = _source(cache, ["AAPL"], client, mode="eod")
        await source._poll_once()
        client.reset_mock()

        await source.add_ticker("V")

        assert cache.get_price("V") == 280.0
        assert cache.get("V").reference_price == 280.0  # No prior bar: own price
        client.get_grouped_daily_aggs.assert_not_called()


class TestLifecycle:
    """Tests for start/stop and ticker management."""

    async def test_start_polls_immediately_and_stop_cancels(self):
        cache = PriceCache()
        source = MassiveDataSource("test-key", cache, poll_interval=60.0)

        with patch("app.market.massive_client.RESTClient") as client_class:
            client_class.return_value.get_snapshot_all.return_value = [_snapshot("AAPL")]
            await source.start([" aapl ", "AAPL"])

        assert source.get_tickers() == ["AAPL"]
        assert cache.get_price("AAPL") == 190.50
        task = source._task
        assert not task.done()

        await source.stop()
        assert task.done()
        await source.stop()  # Idempotent

    async def test_start_survives_a_failed_first_poll(self):
        source = MassiveDataSource("test-key", PriceCache(), poll_interval=60.0)
        with patch("app.market.massive_client.RESTClient") as client_class:
            client_class.return_value.get_snapshot_all.side_effect = RATE_LIMITED
            await source.start(["AAPL"])

        assert not source._task.done()
        await source.stop()

    async def test_loop_keeps_polling(self):
        cache = PriceCache()
        source = MassiveDataSource("test-key", cache, poll_interval=0.01)
        with patch("app.market.massive_client.RESTClient") as client_class:
            get = client_class.return_value.get_snapshot_all
            get.return_value = [_snapshot("AAPL")]
            await source.start(["AAPL"])
            async with asyncio.timeout(5):
                while get.call_count < 3:
                    await asyncio.sleep(0.01)
        await source.stop()

    async def test_add_and_remove_ticker(self):
        cache = PriceCache()
        source = MassiveDataSource("test-key", cache)

        await source.add_ticker("  aapl ")
        await source.add_ticker("AAPL")
        assert source.get_tickers() == ["AAPL"]

        cache.update("AAPL", 190.00)
        await source.remove_ticker("aapl")
        assert source.get_tickers() == []
        assert "AAPL" not in cache
