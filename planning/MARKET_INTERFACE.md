# Market Data Interface — Unified Python API for Stock Prices

*Design doc for `backend/app/market/`. Inputs: `PLAN.md` §6 and §13, `MASSIVE_API.md` (provider research), `MARKET_SIMULATOR.md` (simulator internals). Written 2026-11-27.*

A first implementation of this package already exists in `backend/app/market/`. This document is the **contract**. It keeps the original shape (abstract source → shared cache → readers). The changes listed in §9 were all implemented on 2026-12-24, so "current code bug" notes below describe the code before that date.

---

## 1. Goals

1. **One API for prices, two backends.** Downstream code (SSE, portfolio, trades, LLM context) never knows whether prices come from Massive or the simulator.
2. **Env-driven selection.** If `MASSIVE_API_KEY` is set and non-empty, use Massive. Otherwise use the simulator. No other code paths branch on it.
3. **Reads are cheap and synchronous.** Any request handler can get the latest price with a dict lookup. No awaiting the network in the request path.
4. **Works on every Massive plan,** including the free Basic plan, which has no snapshot access (see `MASSIVE_API.md` §1.1).
5. **Testable.** Sources are injectable, the simulator is seedable, and the Massive client is mockable at one method.

## 2. Architecture

```
                    ┌──────────────────────────┐
 env MASSIVE_API_KEY│ create_market_data_source│  (factory, called once in lifespan)
                    └────────────┬─────────────┘
                                 │ returns one of
             ┌───────────────────┴───────────────────┐
             ▼                                       ▼
   SimulatorDataSource                      MassiveDataSource
   (GBM, 500 ms tick)                       (REST poll: snapshot or EOD mode)
             │  writes                               │  writes
             └───────────────────┬───────────────────┘
                                 ▼
                          PriceCache  (thread-safe, in-memory, versioned)
                                 │  reads (sync)
        ┌──────────────┬─────────┴────────┬────────────────┬──────────────┐
        ▼              ▼                  ▼                ▼              ▼
  SSE /api/stream  GET /api/watchlist  trade execution  portfolio value  LLM context
```

**Push model.** Sources write into the cache on their own schedule, and consumers only ever read the cache. That decouples consumer latency from provider latency and rate limits, and lets any number of SSE clients share one upstream poll.

## 3. Module layout

```
backend/app/market/
├── __init__.py        # public exports (below)
├── models.py          # PriceUpdate (frozen dataclass) + to_dict()
├── cache.py           # PriceCache
├── interface.py       # MarketDataSource ABC
├── tickers.py         # NEW: normalize_ticker(), TICKER_RE
├── factory.py         # create_market_data_source()
├── simulator.py       # GBMSimulator + SimulatorDataSource   (see MARKET_SIMULATOR.md)
├── seed_prices.py     # simulator seed prices / params / correlation groups
├── massive_client.py  # MassiveDataSource
└── stream.py          # create_stream_router() → SSE endpoint
```

Public API (`from app.market import ...`):

```python
PriceUpdate, PriceCache, MarketDataSource,
create_market_data_source, create_stream_router,
normalize_ticker, InvalidTickerError
```

---

## 4. The contract

### 4.1 `PriceUpdate`: the unit of price data

```python
@dataclass(frozen=True, slots=True)
class PriceUpdate:
    ticker: str
    price: float                 # latest price, rounded to 2 dp
    previous_price: float        # price at the previous update (tick-over-tick)
    timestamp: float             # Unix seconds (float), UTC
    reference_price: float       # NEW: baseline for "daily change" (see below)

    change: float                # price - previous_price            (property)
    change_percent: float        # vs previous_price, %             (property)
    direction: str               # "up" | "down" | "flat" vs previous_price (property)
    day_change: float            # NEW: price - reference_price      (property)
    day_change_percent: float    # NEW: vs reference_price, %        (property)
```

`reference_price` resolves PLAN §13.1 #1 ("daily change % has no baseline"):

| Source | `reference_price` |
|---|---|
| Massive, snapshot mode | `prev_day.close` (previous session close), the same baseline as Massive's `todaysChangePerc` |
| Massive, EOD mode | close of the trading day before the latest published day |
| Simulator | the ticker's first price this process lifetime (seed price, or price when added) |
| Fallback (none supplied) | the first price the cache saw for that ticker |

`change`/`direction` drive the **flash animation** (tick-to-tick). `day_change_percent` drives the **"daily change %" column**. They're deliberately different fields.

### 4.2 `PriceCache`: the only thing consumers touch

```python
class PriceCache:
    def update(self, ticker: str, price: float, timestamp: float | None = None,
               reference_price: float | None = None) -> PriceUpdate: ...
    def get(self, ticker: str) -> PriceUpdate | None: ...
    def get_price(self, ticker: str) -> float | None: ...
    def get_all(self) -> dict[str, PriceUpdate]: ...      # shallow copy
    def remove(self, ticker: str) -> None: ...
    @property
    def version(self) -> int: ...                         # bumps on every update/remove
    def __contains__(self, ticker: str) -> bool: ...
    def __len__(self) -> int: ...
```

Rules:
- `update()` sets `previous_price` from the prior entry. On the first update for a ticker, `previous_price == price` (direction `flat`).
- If `reference_price` is `None`, keep the existing entry's reference. If there's no entry, use `price`.
- Prices are rounded to 2 dp on write. Timestamps default to `time.time()`.
- One `threading.Lock` guards the dict, because sources may write from `asyncio.to_thread` workers. Reads return immutable `PriceUpdate`s, so callers never need the lock.
- `remove()` bumps `version` too, so SSE clients see the ticker disappear.

### 4.3 `MarketDataSource`: the abstract interface both backends implement

```python
class MarketDataSource(ABC):
    name: str   # "simulator" | "massive"  (shown in /api/health and logs)

    @abstractmethod
    async def start(self, tickers: list[str]) -> None:
        """Begin producing prices. Must populate the cache for `tickers` before
        returning when it can (simulator: always; Massive: after first poll succeeds),
        then run a background task. Call exactly once."""

    @abstractmethod
    async def stop(self) -> None:
        """Cancel the background task; idempotent. No cache writes after return."""

    @abstractmethod
    async def add_ticker(self, ticker: str) -> None:
        """Start tracking `ticker` (already normalized). No-op if tracked.
        Simulator: priced immediately. Massive: priced immediately if the data is
        already in hand (EOD mode), otherwise on the next poll."""

    @abstractmethod
    async def remove_ticker(self, ticker: str) -> None:
        """Stop tracking and remove from the cache. No-op if not tracked."""

    @abstractmethod
    def get_tickers(self) -> list[str]:
        """Currently tracked tickers (insertion order)."""

    def status(self) -> dict:
        """Optional diagnostics for /api/health, e.g.
        {"source": "massive", "mode": "eod", "last_poll_ok": true, "last_error": null}."""
        return {"source": self.name}
```

Contract notes:
- **Sources never raise out of the background loop.** Errors are logged, the loop keeps going, and the cache keeps its last good values. That's stale but never empty.
- **The source doesn't validate tickers against the real world.** It prices what it can. A ticker the provider doesn't know simply never appears in the cache (§6.3).
- Arguments to `add_ticker` / `remove_ticker` are already normalized by the caller via `normalize_ticker()`. Sources still `upper().strip()` defensively.

### 4.4 Ticker normalization (`tickers.py`)

```python
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")   # AAPL, BRK.B, BF-B

class InvalidTickerError(ValueError): ...

def normalize_ticker(raw: str) -> str:
    t = (raw or "").strip().upper()
    if not TICKER_RE.fullmatch(t):
        raise InvalidTickerError(f"Invalid ticker symbol: {raw!r}")
    return t
```

Every API boundary that accepts a ticker (watchlist POST/DELETE, trade POST, LLM actions) calls this and maps `InvalidTickerError` to HTTP 400.

### 4.5 Factory

```python
def create_market_data_source(price_cache: PriceCache) -> MarketDataSource:
    api_key = os.environ.get("MASSIVE_API_KEY", "").strip()
    if api_key:
        return MassiveDataSource(
            api_key=api_key,
            price_cache=price_cache,
            poll_interval=float(os.environ.get("MASSIVE_POLL_INTERVAL", "15")),
            mode=os.environ.get("MASSIVE_MODE", "auto"),   # auto | snapshot | eod
        )
    return SimulatorDataSource(price_cache=price_cache)
```

| Env var | Default | Meaning |
|---|---|---|
| `MASSIVE_API_KEY` | *(empty)* | Selects Massive when non-empty |
| `MASSIVE_POLL_INTERVAL` | `15` | Seconds between snapshot polls (paid plans). Use 2–5 on paid plans if you want livelier updates. |
| `MASSIVE_MODE` | `auto` | `auto` probes the plan at startup. `snapshot` / `eod` force a mode. |

Only `MASSIVE_API_KEY` is in PLAN §5. The other two are optional knobs with safe defaults, so `.env.example` can stay unchanged.

---

## 5. `MassiveDataSource` design

### 5.1 Two modes

| | **Snapshot mode** (Starter and up) | **EOD mode** (free Basic, or forced) |
|---|---|---|
| Endpoint | `GET /v2/snapshot/locale/us/markets/stocks/tickers?tickers=…` | `GET /v2/aggs/grouped/locale/us/market/stocks/{date}` |
| Client call | `get_snapshot_all("stocks", tickers=[...])` | `get_grouped_daily_aggs(date)` |
| Calls per poll | 1 (all tracked tickers) | 1 (every US stock) |
| Interval | `MASSIVE_POLL_INTERVAL` (15 s) | 3600 s fixed (data changes once per day) |
| Price | `last_trade.price` → `min.close` → `day.close` → `prev_day.close` | latest day's `close` |
| Timestamp | `last_trade.sip_timestamp / 1e9` → `updated / 1e9` → `time.time()` | `timestamp / 1e3` |
| `reference_price` | `prev_day.close` | prior trading day's `close` |
| New ticker | priced on next poll | priced **immediately** from the stored grouped dict (0 calls) |

### 5.2 Mode selection (`MASSIVE_MODE=auto`)

At `start()`, try one snapshot poll for the initial tickers:
- Success → snapshot mode.
- `BadResponse` whose JSON body has `status == "NOT_AUTHORIZED"` → log one clear warning ("Massive plan has no snapshot access; using end-of-day prices, refreshed hourly") and switch to EOD mode.
- Any other error (429, network) → stay in snapshot mode and let the loop retry with backoff. Don't misclassify a transient error as a plan limitation.

### 5.3 Snapshot parsing (fixes the current bug)

```python
def _parse_snapshot(snap) -> tuple[str, float, float, float | None] | None:
    """Return (ticker, price, ts_seconds, reference_price) or None if unusable."""
    lt, mn, day, prev = snap.last_trade, snap.min, snap.day, snap.prev_day
    price = next((p for p in (
        lt.price if lt else None,
        mn.close if mn else None,
        day.close if day else None,
        prev.close if prev else None,
    ) if p), None)
    if not snap.ticker or not price:
        return None
    ts_ns = (lt.sip_timestamp if lt else None) or snap.updated
    ts = ts_ns / 1e9 if ts_ns else time.time()
    return snap.ticker, price, ts, (prev.close if prev and prev.close else None)
```

> **Current code bug:** `massive_client.py` reads `snap.last_trade.timestamp / 1000.0`. `LastTrade` has no `timestamp` attribute (only `sip_timestamp` / `participant_timestamp`, in **nanoseconds**), so every snapshot raises `AttributeError`, gets skipped, and **the cache is never populated with real data**. The unit tests don't catch it because `MagicMock` invents the attribute. Tests must build real `TickerSnapshot.from_dict({...})` objects from the documented JSON instead of `MagicMock`.

### 5.4 EOD mode

```python
async def _load_eod(self) -> None:
    latest_day, latest = await asyncio.to_thread(self._grouped_for_latest_day)   # walks back ≤6 days
    prior_day, prior = await asyncio.to_thread(self._grouped_before, latest_day)  # walks back ≤6 days
    self._eod_latest, self._eod_prior = latest, prior    # {ticker: GroupedDailyAgg}
    for t in self._tickers:
        self._write_eod(t)

def _write_eod(self, ticker: str) -> None:
    bar = self._eod_latest.get(ticker)
    if bar is None:
        return                                    # unknown/delisted: stays unpriced
    ref = self._eod_prior.get(ticker)
    self._cache.update(ticker, bar.close, timestamp=bar.timestamp / 1e3,
                       reference_price=ref.close if ref else None)
```

- Lookback calls are spaced so that startup never exceeds 5 calls/min. In practice it's 2 calls on a weekday and up to 4 after a long weekend. If a 429 still occurs, back off 60 s.
- Re-load hourly, and skip the prior-day fetch if `latest_day` hasn't changed.
- `add_ticker` in EOD mode calls `_write_eod(ticker)` immediately, so the ticker is priced with no API call.
- UX consequence (worth a line in the README): on the free plan, prices are **real but static** (last close). There are no flashes and sparklines stay flat. That's expected behaviour, not a bug. The simulator is the recommended default for demos.

### 5.5 Loop, backoff, threading

```python
async def _poll_loop(self) -> None:
    delay = self._interval
    while True:
        await asyncio.sleep(delay)
        ok = await self._poll_once()          # never raises
        delay = self._interval if ok else min(delay * 2, 300)   # exponential backoff, cap 5 min
```

- All `RESTClient` calls go through `asyncio.to_thread` (the client is sync urllib3).
- Construct `RESTClient(api_key=..., retries=2, read_timeout=10)`. urllib3 handles `Retry-After` on 429.
- `start()` awaits the first poll so the cache is warm before the app starts serving. A failure there is logged, not raised, so the app still boots.
- `status()` exposes `mode`, `last_poll_ok`, `last_error`, `last_success_at` for `/api/health`.

---

## 6. Rules owned by the app layer (not the source)

### 6.1 Which tickers are tracked: watchlist ∪ open positions

Resolves PLAN §13.1 #2. The source tracks whatever it's told. Route handlers keep the invariant:

| Event | Action |
|---|---|
| Startup | `await source.start(sorted(watchlist ∪ positions))` |
| Watchlist add | `await source.add_ticker(t)` |
| Watchlist remove | `await source.remove_ticker(t)` **only if** there's no open position in `t` |
| Buy opens a position | `await source.add_ticker(t)` (no-op if already tracked) |
| Sell closes a position | `await source.remove_ticker(t)` **only if** `t` isn't in the watchlist |

Wrap this in one helper so routes and the chat executor share it:

```python
async def sync_tracked_ticker(db, source: MarketDataSource, ticker: str) -> None:
    wanted = in_watchlist(db, ticker) or has_position(db, ticker)
    tracked = ticker in source.get_tickers()
    if wanted and not tracked:
        await source.add_ticker(ticker)
    elif tracked and not wanted:
        await source.remove_ticker(ticker)
```

### 6.2 Reading prices

```python
price = price_cache.get_price(ticker)          # float | None
upd = price_cache.get(ticker)                  # PriceUpdate | None (for day_change etc.)
snapshot = price_cache.get_all()               # dict for portfolio valuation / LLM context
```

### 6.3 Trading without a price

Resolves PLAN §13.1 #3–4. If `price_cache.get_price(ticker) is None`, reject the trade with **400 `{"detail": "No price available for ZZZZ yet"}`**. Trades always fill at `get_price()` at the moment of execution.

Adding an unknown symbol to the watchlist:
- **Simulator:** accepted. It gets a deterministic synthetic seed price and default params (see `MARKET_SIMULATOR.md` §5).
- **Massive:** accepted into the watchlist and shown as "—" until priced. If no price appears, it's simply not tradable.
- Optional nicety in snapshot mode: if a ticker is still absent after 2 polls, log it once as "unknown to Massive".

---

## 7. Integration

### 7.1 FastAPI lifespan (single init point, PLAN §13.1 #12)

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from app.market import PriceCache, create_market_data_source, create_stream_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()                                        # create + seed if needed
    cache = PriceCache()
    source = create_market_data_source(cache)
    await source.start(load_tracked_tickers())       # watchlist ∪ positions
    app.state.price_cache, app.state.market = cache, source
    snapshot_task = asyncio.create_task(snapshot_loop(cache))   # 30 s portfolio snapshots
    try:
        yield
    finally:
        snapshot_task.cancel()
        await source.stop()

app = FastAPI(lifespan=lifespan)
```

Routers that need the cache/source read them from `request.app.state` (or a small `Depends` helper). Don't use module globals.

### 7.2 SSE wire format (`GET /api/stream/prices`)

- First frame: `retry: 1000\n\n`.
- Then, whenever `cache.version` has changed since the last frame (checked every 500 ms), one event carrying **all** tracked tickers:

```
data: {"AAPL":{"ticker":"AAPL","price":190.52,"previous_price":190.48,"timestamp":1764253200.512,
               "reference_price":190.00,"change":0.04,"change_percent":0.021,"direction":"up",
               "day_change":0.52,"day_change_percent":0.2737}, "MSFT":{...}}
```

- A ticker removed from tracking is absent from the next event. The frontend should drop it.
- `timestamp` is Unix seconds (float, UTC). The frontend multiplies by 1000 for JS `Date`.

> **Current code bug:** `stream.py` defines `router = APIRouter(...)` at **module level** and the factory decorates it. Calling `create_stream_router()` twice (e.g. in tests that build two apps) registers duplicate routes bound to different caches. Create the `APIRouter` inside the factory.

### 7.3 Watchlist endpoint shape (uses the same model)

`GET /api/watchlist` → `[{"ticker": "AAPL", "price": 190.52, "day_change_percent": 0.27, "direction": "up"} | {"ticker": "ZZZZ", "price": null, ...}]`. Built from `cache.get(t)` for each watchlist row.

---

## 8. Testing

| Layer | Approach |
|---|---|
| `PriceUpdate` / `PriceCache` | Pure unit tests: first update is flat, `reference_price` carry-over, rounding, `remove` bumps version, thread-safety smoke test |
| `normalize_ticker` | Table test: `" aapl "→"AAPL"`, `"BRK.B"` ok, `""`/`"A B"`/`"TOOLONGTICKER"` raise |
| Simulator | See `MARKET_SIMULATOR.md` §9 (seeded RNG makes it deterministic) |
| Massive snapshot parsing | Build **real** models: `TickerSnapshot.from_dict(sample_json)` using the documented sample in `MASSIVE_API.md` §2.1. Cover missing `lastTrade`, missing `prevDay`, zero prices, and ns→s conversion. |
| Massive modes | Patch `RESTClient.get_snapshot_all` to raise `BadResponse('{"status":"NOT_AUTHORIZED"}')` and assert a switch to EOD. Patch `get_grouped_daily_aggs` to return `[]` for a weekend date, then data, and assert the lookback works. |
| Backoff | Make the fetch fail N times. Assert the delays double and are capped, and that the cache retains the last good value. |
| Factory | `monkeypatch.setenv/delenv("MASSIVE_API_KEY")`: empty or whitespace gives the simulator. |
| SSE | `httpx.AsyncClient` + `ASGITransport` against an app with a pre-filled cache. Read the first `data:` frame and assert the JSON shape. |
| Live smoke (manual, opt-in) | `MASSIVE_API_KEY=... uv run python market_data_demo.py`. Never in CI. |

---

## 9. Change list (all implemented 2026-12-24)

| # | Change | Why | Size |
|---|---|---|---|
| 1 | Fix snapshot parsing: `sip_timestamp` ns→s, defensive fallbacks (§5.3) | **Real-data mode currently produces no prices** | S |
| 2 | Add EOD mode + `auto` plan detection (§5.1–5.2, §5.4) | **Free Basic plan has no snapshot access** (403 every poll) | M |
| 3 | Replace `MagicMock` snapshots in `test_massive.py` with `TickerSnapshot.from_dict` | Mocks hid bug #1 | S |
| 4 | Add `reference_price` + `day_change[_percent]` to `PriceUpdate` / cache / SSE | Daily change % baseline (PLAN §13.1 #1) | S |
| 5 | Move `APIRouter` creation inside `create_stream_router`; make `PriceCache.remove()` bump `version` | Duplicate routes across app instances; removed tickers otherwise linger in SSE until the next price write | XS |
| 6 | Add `tickers.py` (`normalize_ticker`, `InvalidTickerError`) | PLAN §13.1 #3 | XS |
| 7 | Exponential backoff in the Massive loop; `status()` for health | Graceful 429 / outage handling | S |
| 8 | `name` attribute + `status()` on the ABC | `/api/health` diagnostics | XS |
| 9 | `MASSIVE_POLL_INTERVAL`, `MASSIVE_MODE` env knobs in the factory | Tier-appropriate cadence without code edits | XS |
| 10 | Simulator: seedable RNG, deterministic unknown-ticker seeds, Cholesky guard | See `MARKET_SIMULATOR.md` §10 | S |

Also fixed: the snapshot request passed an enum that the client formatted into an invalid URL (`MASSIVE_API.md` §2.1), and a ticker removed while a poll was in flight reappeared in the cache.
