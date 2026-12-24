# FinAlly Backend

FastAPI backend for the FinAlly AI Trading Workstation.

## Structure

- `db/` - SQLite schema, seed data and connections

- `app/` - Application code
  - `main.py` - App factory and startup/shutdown
  - `portfolio.py`, `watchlist.py`, `chat.py` - Business logic
  - `llm.py` - LLM client and mock
  - `routes/` - HTTP endpoints
  - `schemas.py` - Request and response models
  - `market/` - Market data subsystem
    - `models.py` - PriceUpdate dataclass
    - `cache.py` - Thread-safe price cache
    - `interface.py` - MarketDataSource abstract interface
    - `simulator.py` - GBM-based market simulator
    - `massive_client.py` - Massive/Polygon.io API client
    - `factory.py` - Data source factory
    - `stream.py` - SSE streaming endpoint
    - `seed_prices.py` - Default ticker prices and parameters
    - `tickers.py` - Ticker symbol normalization

- `tests/` - Unit and integration tests
  - `market/` - Market data tests
  - `api/` - Database and endpoint tests

## Running Tests

```bash
# Install dependencies
uv sync --dev

# Run all tests
uv run pytest

# Run with coverage
uv run pytest --cov=app --cov-report=html

# Run specific test file
uv run pytest tests/market/test_simulator.py

# Run with verbose output
uv run pytest -v
```

## Environment Variables

- `MASSIVE_API_KEY` - Optional. If set, use real market data from Massive API. If not set, use the built-in simulator.
- `OPENROUTER_API_KEY` - Required for AI chat, unless `LLM_MOCK` is `true`.
- `LLM_MOCK` - Optional. `true` returns fixed chat replies for testing.
- `DB_PATH` - Optional. SQLite file location, `db/finally.db` in the project root by default.

## Development

```bash
# Install dependencies
uv sync --dev

# Run linter
uv run ruff check .

# Format code
uv run ruff format .
```
