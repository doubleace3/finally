"""Massive (Polygon.io) API client for real market data."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

from massive import RESTClient
from massive.exceptions import BadResponse
from massive.rest.models import GroupedDailyAgg, TickerSnapshot

from .cache import PriceCache
from .interface import MarketDataSource

logger = logging.getLogger(__name__)

EOD_INTERVAL = 3600.0  # End-of-day data changes once per day; refresh hourly
EOD_LOOKBACK_DAYS = 6  # Calendar days to walk back to find a published session
EOD_RETRY_DELAY = 60.0  # First retry after a failed EOD load (free tier: 5 calls/min)
MAX_BACKOFF = 300.0
REQUEST_TIMEOUT = 30.0  # The REST client does not enforce its own timeouts

MODES = ("auto", "snapshot", "eod")

DailyBars = dict[str, GroupedDailyAgg]


class MassiveDataSource(MarketDataSource):
    """MarketDataSource backed by the Massive (Polygon.io) REST API.

    Two modes, because the free plan cannot call the snapshot endpoint:
      - snapshot: one call per poll returns live prices for all tracked tickers.
      - eod: one call returns the last published daily close for every US stock.

    In "auto" mode the source polls snapshots and switches to EOD permanently
    if the API reports that the plan is not entitled to them.
    """

    name = "massive"

    def __init__(
        self,
        api_key: str,
        price_cache: PriceCache,
        poll_interval: float = 15.0,
        mode: str = "auto",
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
        self._api_key = api_key
        self._cache = price_cache
        self._interval = poll_interval
        self._auto = mode == "auto"
        self._mode = "eod" if mode == "eod" else "snapshot"
        self._tickers: list[str] = []
        self._task: asyncio.Task | None = None
        self._client: RESTClient | None = None

        # EOD mode: bars for every US stock on the latest and the prior session
        self._eod_day: date | None = None
        self._eod_latest: DailyBars = {}
        self._eod_prior: DailyBars = {}

        # Diagnostics and backoff
        self._failures = 0
        self._last_error: str | None = None
        self._last_success_at: float | None = None

    async def start(self, tickers: list[str]) -> None:
        self._client = RESTClient(api_key=self._api_key, retries=2)
        self._tickers = list(dict.fromkeys(t.upper().strip() for t in tickers))

        # Do an immediate first poll so the cache has data right away
        await self._poll_once()

        self._task = asyncio.create_task(self._poll_loop(), name="massive-poller")
        logger.info("Massive poller started: %d tickers, %s mode", len(self._tickers), self._mode)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._client = None
        logger.info("Massive poller stopped")

    async def add_ticker(self, ticker: str) -> None:
        ticker = ticker.upper().strip()
        if ticker in self._tickers:
            return
        self._tickers.append(ticker)
        if self._mode == "eod":
            self._write_eod(ticker)  # Already have every ticker's bar: no API call
        logger.info("Massive: added ticker %s", ticker)

    async def remove_ticker(self, ticker: str) -> None:
        ticker = ticker.upper().strip()
        self._tickers = [t for t in self._tickers if t != ticker]
        self._cache.remove(ticker)
        logger.info("Massive: removed ticker %s", ticker)

    def get_tickers(self) -> list[str]:
        return list(self._tickers)

    def status(self) -> dict[str, Any]:
        return {
            "source": self.name,
            "mode": self._mode,
            "last_poll_ok": self._last_success_at is not None and self._failures == 0,
            "last_error": self._last_error,
            "last_success_at": self._last_success_at,
        }

    # --- Polling ---

    async def _poll_loop(self) -> None:
        """Poll on interval, backing off on failure. First poll happened in start()."""
        while True:
            await asyncio.sleep(self._next_delay())
            await self._poll_once()

    def _next_delay(self) -> float:
        """Seconds until the next poll: the normal interval, or exponential backoff."""
        interval = EOD_INTERVAL if self._mode == "eod" else self._interval
        if self._failures == 0:
            return interval
        if self._mode == "eod":
            first_retry, cap = EOD_RETRY_DELAY, MAX_BACKOFF
        else:
            # Never retry faster than the configured interval
            first_retry, cap = interval * 2, max(interval, MAX_BACKOFF)
        return min(first_retry * 2 ** min(self._failures - 1, 10), cap)

    async def _poll_once(self) -> bool:
        """Execute one poll cycle. Never raises; returns whether it succeeded."""
        if not self._client:
            return False

        try:
            if self._mode == "snapshot":
                try:
                    await self._poll_snapshots()
                except BadResponse as e:
                    if not (self._auto and _is_not_authorized(e)):
                        raise
                    logger.warning(
                        "Massive plan has no snapshot access; "
                        "using end-of-day prices, refreshed hourly"
                    )
                    self._mode = "eod"
            if self._mode == "eod":
                await self._poll_eod()
        except Exception as e:
            # Don't re-raise: the cache keeps its last good values and the loop retries.
            # Common failures: 401 (bad key), 429 (rate limit), network errors.
            self._failures += 1
            self._last_error = f"{type(e).__name__}: {e}"
            logger.error("Massive poll failed: %s", self._last_error)
            return False

        self._failures = 0
        self._last_error = None
        self._last_success_at = time.time()
        return True

    async def _call(self, fn, *args) -> Any:
        """Run a synchronous REST call in a thread so the event loop isn't blocked."""
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), REQUEST_TIMEOUT)

    # --- Snapshot mode ---

    async def _poll_snapshots(self) -> None:
        if not self._tickers:
            return  # Omitting tickers would fetch the entire market

        snapshots = await self._call(self._fetch_snapshots, self._client, list(self._tickers))
        for snap in snapshots:
            parsed = _parse_snapshot(snap)
            if parsed is None:
                logger.warning("Skipping snapshot without a price: %s", snap.ticker)
                continue
            ticker, price, timestamp, reference_price = parsed
            # The ticker may have been removed while the request was in flight
            if ticker in self._tickers:
                self._cache.update(ticker, price, timestamp, reference_price)

    @staticmethod
    def _fetch_snapshots(client: RESTClient, tickers: list[str]) -> list[TickerSnapshot]:
        # Not SnapshotMarketType.STOCKS: the client formats the enum into the URL as
        # "SnapshotMarketType.STOCKS" and requests a path that doesn't exist.
        return client.get_snapshot_all(market_type="stocks", tickers=tickers)

    # --- End-of-day mode ---

    async def _poll_eod(self) -> None:
        client = self._client
        day, latest = await self._call(self._fetch_latest_bars, client, _market_date())
        if day != self._eod_day:
            _, prior = await self._call(self._fetch_latest_bars, client, day - timedelta(days=1))
            self._eod_prior = prior
            self._eod_day = day
        self._eod_latest = latest
        for ticker in self._tickers:
            self._write_eod(ticker)

    @staticmethod
    def _fetch_latest_bars(client: RESTClient, day: date) -> tuple[date, DailyBars]:
        """Return the most recent published session on or before `day`."""
        not_authorized: BadResponse | None = None
        for _ in range(EOD_LOOKBACK_DAYS + 1):
            if day.weekday() < 5:  # Don't spend rate limit on weekends
                try:
                    bars = client.get_grouped_daily_aggs(day.isoformat(), adjusted=True)
                except BadResponse as e:
                    # A plan may refuse a session it can't see yet: try an earlier one
                    if not _is_not_authorized(e):
                        raise
                    not_authorized = e
                    bars = []
                if bars:
                    return day, {bar.ticker: bar for bar in bars}
            day -= timedelta(days=1)
        raise not_authorized or RuntimeError("No end-of-day data in the lookback window")

    def _write_eod(self, ticker: str) -> None:
        bar = self._eod_latest.get(ticker)
        if bar is None or not bar.close:
            return  # Unknown to Massive: stays unpriced
        prior = self._eod_prior.get(ticker)
        self._cache.update(
            ticker,
            bar.close,
            timestamp=bar.timestamp / 1e3 if bar.timestamp else None,  # ms → s
            reference_price=(prior.close or None) if prior else None,
        )


def _market_date() -> date:
    """Today's date in US Eastern standard time (no tz database needed)."""
    return (datetime.now(UTC) - timedelta(hours=5)).date()


def _is_not_authorized(error: BadResponse) -> bool:
    """Whether the API refused because of the plan, not a transient failure."""
    try:
        body = json.loads(str(error))
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "NOT_AUTHORIZED"


def _parse_snapshot(snap: TickerSnapshot) -> tuple[str, float, float, float | None] | None:
    """Return (ticker, price, unix_seconds, reference_price), or None if unusable.

    Any nested object can be missing, and prices can be zero after the daily reset.
    """
    last, minute, day, prev = snap.last_trade, snap.min, snap.day, snap.prev_day
    price = (
        (last and last.price)
        or (minute and minute.close)
        or (day and day.close)
        or (prev and prev.close)
    )
    if not snap.ticker or not price:
        return None

    timestamp_ns = (last and last.sip_timestamp) or snap.updated
    timestamp = timestamp_ns / 1e9 if timestamp_ns else time.time()
    return snap.ticker, price, timestamp, (prev and prev.close) or None
