# Massive API (formerly Polygon.io) — Stock Price Reference for FinAlly

*Researched 2026-11-27 against the live docs at `massive.com/docs` and the published Python client `massive==2.12.0` (source inspected directly). Plan prices and limits change; re-check https://massive.com/pricing before relying on them.*

This document covers only what FinAlly needs: **current prices for a list of tickers** (real-time or delayed) and **end-of-day (EOD) prices for a list of tickers**. The design that consumes this lives in `MARKET_INTERFACE.md`.

---

## 1. Basics

| Item | Value |
|---|---|
| Company | Massive.com. Polygon.io rebranded as Massive on 2025-10-30. Old keys keep working. |
| REST base URL | `https://api.massive.com`. `https://api.polygon.io` still works during the transition. |
| Auth | `Authorization: Bearer <KEY>` header (the Python client uses this), or `?apiKey=<KEY>` query param |
| Python package | `massive` on PyPI (`uv add massive`). This is the renamed `polygon-api-client`, and the import is `from massive import RESTClient`. |
| Client env var | `RESTClient()` reads `MASSIVE_API_KEY` by default. That's the same name FinAlly uses. |
| Ticker format | Case-sensitive, uppercase (`AAPL`, `BRK.B`). |
| Data scope | US equities. OTC is excluded unless `include_otc=true`. |

### 1.1 Plans and what they unlock (Stocks)

| Plan | Price/mo | Rate limit | Recency | Snapshot endpoints | Last trade/quote | Aggregates / EOD |
|---|---|---|---|---|---|---|
| **Basic** (free) | $0 | **5 calls/min** | **End-of-day only** | ❌ not included | ❌ | ✅ (2 yrs history) |
| Starter | ~$29 | Unlimited* | 15-min delayed | ✅ | ❌ | ✅ (5 yrs) |
| Developer | ~$79 | Unlimited* | 15-min delayed | ✅ | ✅ | ✅ (10 yrs) |
| Advanced | $199 | Unlimited* | **Real-time** | ✅ | ✅ | ✅ (all) |
| Business | custom | Unlimited* | Real-time | ✅ (+ `fmv`) | Expansion add-on | ✅ (all) |

\*"Unlimited" means no per-minute cap. Massive still asks clients to stay under roughly 100 req/s.

> **Critical for FinAlly:** the free Basic plan **cannot call the snapshot endpoints** (they return `NOT_AUTHORIZED`). On Basic, the only option is EOD data from the aggregates endpoints. A poller that calls `get_snapshot_all` every 15 s on a free key gets a 403 every time and never produces a price. `MARKET_INTERFACE.md` §5 handles this with an EOD fallback mode.

---

## 2. Current prices for many tickers (paid plans)

### 2.1 Full Market Snapshot (recommended: one call for the whole watchlist)

```
GET /v2/snapshot/locale/us/markets/stocks/tickers?tickers=AAPL,MSFT,TSLA
```

| Query param | Notes |
|---|---|
| `tickers` | Comma-separated, case-sensitive. **Omit it to get all ~10,000 tickers**, which is a huge payload, so always pass the list. |
| `include_otc` | Default `false` |

- **Plans:** Starter and up. It's 15-min delayed on Starter/Developer and real-time on Advanced/Business.
- **Daily reset:** snapshot data is cleared around 3:30 AM ET. It repopulates from about 4:00 AM ET as pre-market trades arrive. Between those times, `day` / `lastTrade` may be empty or zero, but `prevDay` is still present.
- **Unknown tickers** are simply absent from the `tickers` array. You don't get an error.

**Response** (abbreviated real sample):

```json
{
  "status": "OK",
  "count": 1,
  "tickers": [
    {
      "ticker": "AAPL",
      "todaysChange": -0.124,
      "todaysChangePerc": -0.601,
      "updated": 1605192894630916600,
      "day":     {"o": 20.64, "h": 20.64, "l": 20.506, "c": 20.506, "v": 37216, "vw": 20.616},
      "prevDay": {"o": 20.79, "h": 21.0,  "l": 20.5,   "c": 20.63,  "v": 292738, "vw": 20.6939},
      "min":     {"o": 20.506, "h": 20.506, "l": 20.506, "c": 20.506, "v": 5000, "av": 37216, "n": 1, "t": 1684428600000},
      "lastTrade": {"p": 20.506, "s": 2416, "t": 1605192894630916600, "x": 4, "i": "71675577320245", "c": [14, 41]},
      "lastQuote": {"p": 20.5, "s": 13, "P": 20.6, "S": 22, "t": 1605192959994246100}
    }
  ]
}
```

| Field | Meaning | Units |
|---|---|---|
| `lastTrade.p` | Last trade price, **the price FinAlly should use** | USD |
| `lastTrade.t` | SIP timestamp | **nanoseconds** since epoch |
| `updated` | Last update of this snapshot | **nanoseconds** |
| `min.t` | Minute bar start | **milliseconds** |
| `prevDay.c` | Previous session close, the baseline for "daily change %" | USD |
| `todaysChange` / `todaysChangePerc` | Change vs `prevDay.c` | USD / % |
| `day.c` | Running close of today's bar | USD |
| `lastQuote.p` / `lastQuote.P` | Bid / ask (lowercase is bid) | USD |

**Python client:**

```python
from massive import RESTClient

client = RESTClient(api_key="...")  # or RESTClient() with MASSIVE_API_KEY set

snaps = client.get_snapshot_all(
    market_type="stocks",                    # NOT SnapshotMarketType.STOCKS, see below
    tickers=["AAPL", "MSFT", "TSLA"],        # list is joined with commas by the client
)
for s in snaps:                              # list[TickerSnapshot]
    last = s.last_trade                      # LastTrade | None
    price = last.price if last and last.price else (s.day.close if s.day else None)
    ts_ns = last.sip_timestamp if last else s.updated   # NANOSECONDS
    prev_close = s.prev_day.close if s.prev_day else None
    print(s.ticker, price, ts_ns / 1e9 if ts_ns else None, prev_close, s.todays_change_percent)
```

**`TickerSnapshot` model attributes** (snake_case in the client, from `massive/rest/models/snapshot.py`):
`ticker, day: Agg, prev_day: Agg, min: MinuteSnapshot, last_trade: LastTrade, last_quote: LastQuote, todays_change, todays_change_percent, updated, fair_market_value`.

- `Agg`: `open, high, low, close, volume, vwap, timestamp, transactions, otc`
- `LastTrade`: `ticker, price, size, exchange, conditions, id, sip_timestamp, participant_timestamp, trf_timestamp, sequence_number, tape, trf_id, correction`

> ⚠️ **Pass `"stocks"`, not `SnapshotMarketType.STOCKS`.** The client (checked in 2.2.0) formats the enum into the URL and requests `/locale/global/markets/SnapshotMarketType.STOCKS/`, which doesn't exist.

> ⚠️ **`LastTrade` has no `.timestamp` attribute.** Use `sip_timestamp`, which is in nanoseconds. Any of the nested objects can be `None` (e.g. `lastTrade` is omitted if your plan lacks trades, or before the first trade of the day). Access them defensively.

### 2.2 Unified Snapshot (v3): an alternative with richer session data

```
GET /v3/snapshot?ticker.any_of=AAPL,MSFT,TSLA&limit=250
```

- Up to **250 tickers** per request. 251 or more returns HTTP 400 (no silent truncation). `limit` defaults to 10, so **pass `limit=250`**, otherwise results paginate via `next_url`.
- Same plan access as 2.1 (Starter+).
- Each result has `ticker, name, type, market_status` (`open` / `closed` / `early_trading` / `late_trading` / `overnight_trading`), `last_trade`, `last_quote`, `last_minute`, and `session` (`price, open, high, low, close, previous_close, change, change_percent, early_/regular_/late_trading_change[_percent], volume`).
- Unknown tickers come back as items with `"error": "NOT_FOUND", "message": "Ticker not found."`. That's handy for validation.

```python
for s in client.list_universal_snapshots(ticker_any_of=["AAPL", "MSFT", "ZZZZ"], limit=250):
    if s.error:
        print(s.ticker, "invalid:", s.message)
        continue
    print(s.ticker, s.market_status, s.session.price, s.session.previous_close, s.session.change_percent)
```

`list_universal_snapshots` returns an iterator that auto-paginates (each page costs one API call).

### 2.3 Single-ticker endpoints (only if you need one symbol)

| Endpoint | Client method | Plans |
|---|---|---|
| `GET /v2/snapshot/locale/us/markets/stocks/tickers/{T}` | `get_snapshot_ticker("stocks", "AAPL")` | Starter+ |
| `GET /v2/last/trade/{T}` | `get_last_trade("AAPL")` → `LastTrade` | Developer, Advanced, Business+Expansion (**not** Basic/Starter) |
| `GET /v2/last/nbbo/{T}` | `get_last_quote("AAPL")` → `LastQuote` | Same as last trade |

These are N calls for N tickers. Prefer 2.1 for a watchlist.

---

## 3. End-of-day prices for many tickers (works on the free plan)

### 3.1 Grouped Daily (Daily Market Summary): **one call, every US stock**

```
GET /v2/aggs/grouped/locale/us/market/stocks/{YYYY-MM-DD}?adjusted=true
```

- **All plans, including Basic.** EOD on Basic, 15-min delayed on Starter/Developer, real-time on Advanced+.
- Returns OHLCV for ~10k tickers for one trading date in a single call. You filter to your watchlist client-side. **This is the most rate-limit-efficient way to price a watchlist on the free plan**: one call regardless of watchlist size.
- For a weekend, a holiday, or a date not yet published on your plan (e.g. "today" on Basic), you get `resultsCount: 0` and no `results` key. Walk back one day at a time.

```json
{"status": "OK", "adjusted": true, "queryCount": 10342, "resultsCount": 10342,
 "results": [{"T": "AAPL", "o": 115.55, "h": 117.59, "l": 114.13, "c": 115.97,
              "v": 131704427, "vw": 116.3058, "n": 806431, "t": 1605042000000}]}
```

`t` is in **milliseconds** (end of the aggregate window).

```python
from datetime import date, timedelta

def latest_grouped_daily(client: RESTClient, max_lookback: int = 6) -> tuple[date, dict]:
    """Return (trading_date, {ticker: GroupedDailyAgg}) for the most recent published day."""
    d = date.today()
    for _ in range(max_lookback):
        aggs = client.get_grouped_daily_aggs(d.isoformat(), adjusted=True)  # list[GroupedDailyAgg]
        if aggs:
            return d, {a.ticker: a for a in aggs}
        d -= timedelta(days=1)
    raise RuntimeError("No grouped daily data found in lookback window")

day, bars = latest_grouped_daily(client)
for t in ["AAPL", "MSFT", "TSLA"]:
    bar = bars.get(t)
    print(t, day, bar.close if bar else "unknown ticker")
```

To get **previous close** as the daily-change baseline on Basic, call it twice: the latest day (close = "price") and the trading day before it (close = baseline). That's 2–6 calls at startup, well under 5/min if the lookback is spaced or capped.

`GroupedDailyAgg` attributes: `ticker, open, high, low, close, volume, vwap, timestamp, transactions, otc`.

### 3.2 Previous Day Bar: one ticker per call

```
GET /v2/aggs/ticker/{T}/prev?adjusted=true
```

All plans. `client.get_previous_close_agg("AAPL")` returns a **list** of `PreviousCloseAgg` (normally one element) with `ticker, open, high, low, close, volume, vwap, timestamp, transactions`. It costs N calls for N tickers, which isn't usable for a 10-ticker watchlist on 5 calls/min. Use 3.1.

### 3.3 Daily Open/Close: one ticker, one date, includes extended hours

```
GET /v1/open-close/{T}/{YYYY-MM-DD}?adjusted=true
```

```json
{"status": "OK", "symbol": "AAPL", "from": "2023-01-09", "open": 324.66, "high": 326.2,
 "low": 322.3, "close": 325.12, "volume": 26122646, "preMarket": 324.5, "afterHours": 322.1}
```

`client.get_daily_open_close_agg("AAPL", "2023-01-09")` returns `DailyOpenCloseAgg` with `symbol, from_, open, high, low, close, volume, pre_market, after_hours`. All plans. Returns 404 / `NOT_FOUND` for non-trading days.

### 3.4 Custom Bars (aggregates): history for charts

```
GET /v2/aggs/ticker/{T}/range/{multiplier}/{timespan}/{from}/{to}?adjusted=true&sort=asc&limit=50000
```

`timespan` ∈ `second, minute, hour, day, week, month, quarter, year`. `from`/`to` are `YYYY-MM-DD` or ms timestamps (inclusive). All plans, with history depth per plan (see §1.1).

```python
bars = list(client.list_aggs("AAPL", 1, "day", "2026-10-01", "2026-11-26", adjusted=True, sort="asc", limit=50000))
closes = [(b.timestamp, b.close) for b in bars]     # timestamp in ms
```

`list_aggs` auto-paginates via `next_url`, and each page is a call. `get_aggs(...)` returns a single page as a list. FinAlly doesn't need this for v1 (charts come from the SSE stream), but it's the endpoint for a future "load history" feature.

---

## 4. Supporting endpoints

| Purpose | Endpoint | Client | Plans |
|---|---|---|---|
| Is the market open now? | `GET /v1/marketstatus/now` | `get_market_status()` → `MarketStatus(market="open"/"closed"/"extended-hours", early_hours, after_hours, server_time, exchanges)` | All |
| Validate a symbol / get name | `GET /v3/reference/tickers/{T}` | `get_ticker_details("AAPL")` (404 → `BadResponse` if unknown) | All |
| Search symbols | `GET /v3/reference/tickers?search=...&market=stocks&active=true` | `list_tickers(search="apple", market="stocks", active=True, limit=10)` | All |

On Basic, every one of these costs one of the 5 calls/min. Don't validate tickers via the reference API in the hot path.

---

## 5. WebSocket streaming (documented for completeness; **not used** by FinAlly)

```python
from massive import WebSocketClient
from massive.websocket.models import WebSocketMessage

ws = WebSocketClient(api_key="...", subscriptions=["T.AAPL", "T.MSFT"])  # T.=trades, Q.=quotes, AM.=minute aggs, A.=second aggs
def handle(msgs: list[WebSocketMessage]):
    for m in msgs:
        print(m)
ws.run(handle_msg=handle)   # blocking; there is also an async `connect()`
```

- Endpoints: `wss://socket.massive.com/stocks` (real-time, Advanced+) and `wss://delayed.massive.com/stocks` (15-min delayed, Starter/Developer). Not available on Basic.
- Usually one concurrent connection per asset class per key.
- PLAN.md chose REST polling for simplicity and tier compatibility. A WebSocket source could be added later behind the same `MarketDataSource` interface.

---

## 6. Python client behaviour and gotchas

1. **The client is synchronous** (urllib3). Inside FastAPI, call it via `await asyncio.to_thread(client.get_snapshot_all, ...)` so the event loop isn't blocked.
2. **Constructor:** `RESTClient(api_key=None→env MASSIVE_API_KEY, connect_timeout=10.0, read_timeout=10.0, retries=3, base="https://api.massive.com", pagination=True, ...)`. It raises `massive.exceptions.AuthError` immediately if no key is found.
3. **Errors:** any non-200 raises `massive.exceptions.BadResponse(body_text)`. The HTTP status code is *not* an attribute, so parse the JSON body:
   - 401/403 for a plan without access: `{"status": "NOT_AUTHORIZED", "message": "You are not entitled to this data. Please upgrade your plan at https://massive.com/pricing", "request_id": "..."}`
   - 429 for a rate limit: `{"status": "ERROR", "error": "You've exceeded the maximum requests per minute, please wait or upgrade your subscription..."}`
   - Unknown ticker on per-ticker endpoints: `{"status": "NOT_FOUND", ...}`

   urllib3 already retries `429/413/503` (honouring `Retry-After`) up to `retries` times before raising.
4. **Empty results don't raise.** A missing `results` / `tickers` key returns `[]`. "No data" and "unknown tickers" look identical to "empty list".
5. **Timestamps are mixed units.** Trades, quotes and snapshot `updated` are in **ns**. Aggregate bars (`t`) and `min.t` are in **ms**. Convert to Unix seconds (float) at the boundary.
6. **Pagination:** `list_*` methods return iterators that fetch further pages lazily. On Basic, each page counts against 5/min.
7. **Adjusted prices:** aggregates default to split-adjusted. Snapshots are raw last-trade prices. For FinAlly the difference only matters across a split.
8. **`raw=True`** on any method returns the urllib3 `HTTPResponse`, which is useful for debugging the exact JSON.

### 6.1 Raw HTTP (debugging without the client)

```bash
curl -s -H "Authorization: Bearer $MASSIVE_API_KEY" \
  "https://api.massive.com/v2/snapshot/locale/us/markets/stocks/tickers?tickers=AAPL,MSFT" | jq '.tickers[] | {ticker, p: .lastTrade.p, prev: .prevDay.c}'

curl -s "https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/2026-11-25?adjusted=true&apiKey=$MASSIVE_API_KEY" \
  | jq '.results[] | select(.T=="AAPL" or .T=="MSFT")'
```

---

## 7. Recipe: detect the plan tier at startup

There's no "what plan am I on" endpoint. Probe it with one cheap snapshot call:

```python
import json
from massive.exceptions import BadResponse

def supports_snapshots(client: RESTClient) -> bool:
    try:
        client.get_snapshot_all("stocks", tickers=["AAPL"])
        return True
    except BadResponse as e:
        try:
            status = json.loads(str(e)).get("status")
        except ValueError:
            status = None
        if status == "NOT_AUTHORIZED":
            return False
        raise   # 429 / network / other: let caller retry, don't misclassify
```

---

## 8. Recommendations for FinAlly

| Situation | Endpoint | Poll interval | Calls per poll |
|---|---|---|---|
| Paid plan (Starter+) | Full Market Snapshot `tickers=<all tracked>` | 15 s default, configurable down to 2 s | 1 |
| Free plan (Basic) | Grouped Daily, latest published day (+ prior day once, for the baseline) | 1 h (data changes once per day) | 1 |
| Ticker added mid-session, Basic | Look it up in the **already-fetched** grouped-daily dict | — | 0 |
| Ticker added mid-session, paid | Picked up on the next snapshot poll | — | 0 |

- Price = `last_trade.price`, falling back to `min.close`, then `day.close`, then `prev_day.close` (snapshot), or `close` (grouped daily).
- Daily-change baseline = `prev_day.close` (snapshot) or the prior trading day's `close` (grouped daily).
- Timestamp = `last_trade.sip_timestamp / 1e9`, falling back to `updated / 1e9` (snapshot), or `timestamp / 1e3` (aggregates).
- Unknown ticker = absent from the response. It stays unpriced, and trades on it are rejected (see `MARKET_INTERFACE.md`).

## Sources

- Full Market Snapshot: https://massive.com/docs/rest/stocks/snapshots/full-market-snapshot
- Unified Snapshot: https://massive.com/docs/rest/stocks/snapshots/unified-snapshot
- Single Ticker Snapshot: https://massive.com/docs/rest/stocks/snapshots/single-ticker-snapshot
- Last Trade: https://massive.com/docs/rest/stocks/trades-quotes/last-trade
- Daily Market Summary (grouped): https://massive.com/docs/rest/stocks/aggregates/daily-market-summary
- Previous Day Bar: https://massive.com/docs/rest/stocks/aggregates/previous-day-bar
- Daily Ticker Summary: https://massive.com/docs/rest/stocks/aggregates/daily-ticker-summary
- Custom Bars: https://massive.com/docs/rest/stocks/aggregates/custom-bars
- Max tickers per snapshot (KB): https://massive.com/knowledge-base/article/what-is-the-max-number-of-tickers-i-can-pass-through-polygons-snapshot
- Pricing: https://massive.com/pricing and https://massive.com/stocks
- Python client: https://github.com/massive-com/client-python (`massive` 2.12.0 on PyPI)
