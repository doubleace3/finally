"""Portfolio endpoints.

Handlers are async and run their (short) SQLite queries on the event loop, where
the market data source must be called too.
"""

from fastapi import APIRouter

from app import portfolio
from app.dependencies import Cache, Conn, Source
from app.schemas import HistoryPoint, Portfolio, TradeRequest, TradeResponse
from app.watchlist import sync_tracked_ticker

router = APIRouter(prefix="/api/portfolio", tags=["portfolio"])


@router.get("")
async def get_portfolio(conn: Conn, cache: Cache) -> Portfolio:
    return portfolio.get_portfolio(conn, cache)


@router.post("/trade")
async def trade(order: TradeRequest, conn: Conn, cache: Cache, source: Source) -> TradeResponse:
    executed = portfolio.execute_trade(conn, cache, order.ticker, order.side, order.quantity)
    await sync_tracked_ticker(conn, source, executed.ticker)
    return TradeResponse(trade=executed, portfolio=portfolio.get_portfolio(conn, cache))


@router.get("/history")
async def get_history(conn: Conn) -> list[HistoryPoint]:
    return portfolio.get_history(conn)
