"""Objects shared by route handlers, taken from the running app."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request

from app.market import MarketDataSource, PriceCache
from db import connect


def _get_cache(request: Request) -> PriceCache:
    return request.app.state.price_cache


def _get_source(request: Request) -> MarketDataSource:
    return request.app.state.market_source


async def _get_conn(request: Request) -> AsyncIterator[sqlite3.Connection]:
    # Async on purpose: SQLite connections must stay on the thread that opened them.
    with connect(request.app.state.db_path) as conn:
        yield conn


Cache = Annotated[PriceCache, Depends(_get_cache)]
Source = Annotated[MarketDataSource, Depends(_get_source)]
Conn = Annotated[sqlite3.Connection, Depends(_get_conn)]
