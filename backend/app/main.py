"""FastAPI application.

Run from backend/ with:
    uv run uvicorn --factory app.main:create_app_from_env --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import truststore
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.chat import ChatError
from app.llm import Llm, create_llm
from app.market import (
    InvalidTickerError,
    MarketDataSource,
    PriceCache,
    create_market_data_source,
    create_stream_router,
)
from app.portfolio import TradeError, record_snapshot
from app.routes import chat, portfolio, system, watchlist
from app.watchlist import get_tracked_tickers
from db import connect, init_db

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_INTERVAL = 30.0


def create_app_from_env() -> FastAPI:
    """Create the app from environment variables and the project's .env file."""
    # Verify HTTPS with the operating system's certificates instead of Python's bundled
    # list, which breaks behind antivirus software and proxies that inspect traffic.
    truststore.inject_into_ssl()
    load_dotenv(PROJECT_ROOT / ".env")  # Doesn't override variables that are already set
    db_path = os.environ.get("DB_PATH", "").strip() or PROJECT_ROOT / "db" / "finally.db"
    return create_app(Path(db_path))


def create_app(
    db_path: Path,
    create_source: Callable[[PriceCache], MarketDataSource] = create_market_data_source,
    snapshot_interval: float = SNAPSHOT_INTERVAL,
    llm: Llm | None = None,
) -> FastAPI:
    """Create the app. The LLM defaults to the one selected by LLM_MOCK."""
    cache = PriceCache()
    source = create_source(cache)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(db_path)
        with connect(db_path) as conn:
            tickers = get_tracked_tickers(conn)
        await source.start(tickers)
        # The first iteration runs right away, so the P&L chart is never empty
        snapshots = asyncio.create_task(_record_snapshots(db_path, cache, snapshot_interval))
        try:
            yield
        finally:
            snapshots.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await snapshots
            await source.stop()

    app = FastAPI(title="FinAlly", lifespan=lifespan)
    app.state.db_path = db_path
    app.state.price_cache = cache
    app.state.market_source = source
    app.state.llm = llm or create_llm()

    app.add_exception_handler(InvalidTickerError, _bad_request)
    app.add_exception_handler(TradeError, _bad_request)
    app.add_exception_handler(ChatError, _bad_request)
    app.include_router(create_stream_router(cache))
    app.include_router(portfolio.router)
    app.include_router(watchlist.router)
    app.include_router(chat.router)
    app.include_router(system.router)
    return app


async def _bad_request(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=400)


async def _record_snapshots(db_path: Path, cache: PriceCache, interval: float) -> None:
    while True:
        try:
            with connect(db_path) as conn:
                record_snapshot(conn, cache)
        except Exception:
            logger.exception("Portfolio snapshot failed")
        await asyncio.sleep(interval)
