# Backend — Developer Guide

## Project Setup

```bash
cd backend
uv sync --extra dev   # Install all dependencies including test/lint tools
```

## Running the App

```bash
uv run uvicorn --factory app.main:create_app_from_env --port 8000 --timeout-graceful-shutdown 3
```

The shutdown timeout matters: without it, uvicorn waits for open SSE streams to end.

## Application Structure

- `app/main.py` — `create_app()` wires everything together; its lifespan initializes the database, starts the market data source and records portfolio snapshots
- `app/portfolio.py` — valuation, `execute_trade()`, history. Raises `TradeError` with a user-facing message (HTTP 400)
- `app/watchlist.py` — watchlist changes and `sync_tracked_ticker()`
- `app/chat.py` — `handle_message()`: builds the prompt, calls the LLM, executes its actions and stores the conversation
- `app/llm.py` — the structured reply model, `call_llm()` (LiteLLM → OpenRouter → Cerebras) and `mock_llm()` (`LLM_MOCK=true`). Tests inject their own with `create_app(..., llm=...)`
- `app/routes/` — thin HTTP handlers; `app/schemas.py` — request/response models; `app/dependencies.py` — `Conn`, `Cache`, `Source`
- `db/` — `schema.sql`, `init_db()`, `connect()`, `transaction()`

Rules for new code:
- Call `execute_trade()` and then `sync_tracked_ticker()`, so prices are tracked for exactly the watchlist plus open positions. The watchlist functions sync by themselves
- `execute_trade()` opens its own transaction, so don't call it inside another
- Make handlers `async`: the market data source must be called on the event loop
- API tests use the fixtures in `tests/api/conftest.py`, which price every ticker at $100

## Market Data API

The market data subsystem lives in `app/market/`. Use these imports:

```python
from app.market import PriceCache, PriceUpdate, MarketDataSource, create_market_data_source
from app.market import normalize_ticker, InvalidTickerError
```

### Core Types

- **`PriceUpdate`** — Immutable dataclass: `ticker`, `price`, `previous_price`, `timestamp`, `reference_price`, plus properties `change`, `change_percent`, `direction` ("up"/"down"/"flat") versus the previous tick, `day_change`, `day_change_percent` versus the reference price, and `to_dict()` for JSON serialization.

- **`PriceCache`** — Thread-safe in-memory store. Key methods:
  - `update(ticker, price, timestamp=None, reference_price=None) -> PriceUpdate`
  - `get(ticker) -> PriceUpdate | None`
  - `get_price(ticker) -> float | None`
  - `get_all() -> dict[str, PriceUpdate]`
  - `remove(ticker)`
  - `version` property — monotonic counter, increments on every update or removal (for SSE change detection)

- **`MarketDataSource`** — Abstract interface implemented by `SimulatorDataSource` and `MassiveDataSource`. Lifecycle: `start(tickers)` -> `add_ticker()` / `remove_ticker()` -> `stop()`. `status()` returns diagnostics for the health endpoint.

- **`normalize_ticker(raw)`** — Call at every boundary that accepts a ticker. Raises `InvalidTickerError` (map to HTTP 400).

- **`create_market_data_source(cache)`** — Factory. Returns `MassiveDataSource` if `MASSIVE_API_KEY` is set, otherwise `SimulatorDataSource`. Massive uses live snapshots on paid plans and falls back to end-of-day closes on the free plan. Optional: `MASSIVE_POLL_INTERVAL` (seconds, default 15) and `MASSIVE_MODE` (`auto`, `snapshot`, `eod`).

### Testing Massive

Build responses with the library's models (`TickerSnapshot.from_dict(...)`), never `MagicMock`, which invents attributes and has hidden real bugs here.

### SSE Streaming

```python
from app.market import create_stream_router

router = create_stream_router(price_cache)  # Returns FastAPI APIRouter
# Endpoint: GET /api/stream/prices (text/event-stream)
```

### Seed Data

Default tickers: AAPL, GOOGL, MSFT, AMZN, TSLA, NVDA, META, JPM, V, NFLX. Seed prices and per-ticker volatility/drift params are in `app/market/seed_prices.py`.

## Running Tests

```bash
uv run --extra dev pytest -v              # All tests
uv run --extra dev pytest --cov=app       # With coverage
uv run --extra dev ruff check app/ tests/ # Lint
```

## Demo

```bash
uv run market_data_demo.py   # Live terminal dashboard with simulated prices
```
