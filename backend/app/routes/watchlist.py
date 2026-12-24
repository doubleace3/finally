"""Watchlist endpoints."""

from fastapi import APIRouter, HTTPException, Response, status

from app import watchlist
from app.dependencies import Cache, Conn, Source
from app.market import normalize_ticker
from app.schemas import WatchlistItem, WatchlistRequest

router = APIRouter(prefix="/api/watchlist", tags=["watchlist"])


@router.get("")
async def get_watchlist(conn: Conn, cache: Cache) -> list[WatchlistItem]:
    return watchlist.get_watchlist(conn, cache)


@router.post("", status_code=status.HTTP_201_CREATED)
async def add_ticker(
    body: WatchlistRequest, response: Response, conn: Conn, cache: Cache, source: Source
) -> WatchlistItem:
    """Returns 201 if the ticker was added, 200 if it was already there."""
    if not await watchlist.add_ticker(conn, source, body.ticker):
        response.status_code = status.HTTP_200_OK
    return watchlist.get_item(cache, normalize_ticker(body.ticker))


@router.delete("/{ticker}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_ticker(ticker: str, conn: Conn, source: Source) -> None:
    if not await watchlist.remove_ticker(conn, source, ticker):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"{normalize_ticker(ticker)} is not on the watchlist"
        )
