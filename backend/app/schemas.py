"""API request and response models. The contract is PLAN.md section 8."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

Side = Literal["buy", "sell"]


class TradeRequest(BaseModel):
    ticker: str
    side: Side
    quantity: float


class Trade(BaseModel):
    id: str
    ticker: str
    side: Side
    quantity: float
    price: float
    executed_at: str


class Position(BaseModel):
    """Price-derived fields are None while the ticker has no price."""

    ticker: str
    quantity: float
    avg_cost: float
    current_price: float | None = None
    market_value: float | None = None
    unrealized_pnl: float | None = None
    unrealized_pnl_percent: float | None = None


class Portfolio(BaseModel):
    cash_balance: float
    total_value: float
    unrealized_pnl: float
    positions: list[Position]


class TradeResponse(BaseModel):
    trade: Trade
    portfolio: Portfolio


class HistoryPoint(BaseModel):
    recorded_at: str
    total_value: float


class WatchlistRequest(BaseModel):
    ticker: str


class WatchlistItem(BaseModel):
    """All fields except the ticker are None while it has no price."""

    ticker: str
    price: float | None = None
    previous_price: float | None = None
    day_change_percent: float | None = None
    direction: str | None = None


ActionStatus = Literal["executed", "failed"]


class ChatRequest(BaseModel):
    message: str


class TradeResult(BaseModel):
    ticker: str
    side: Side
    quantity: float
    price: float | None = None
    status: ActionStatus
    error: str | None = None


class WatchlistResult(BaseModel):
    ticker: str
    action: Literal["add", "remove"]
    status: ActionStatus
    error: str | None = None


class ChatActions(BaseModel):
    """Outcome of every action the assistant took. Also stored with its message."""

    trades: list[TradeResult] = []
    watchlist_changes: list[WatchlistResult] = []


class ChatResponse(BaseModel):
    message: str
    actions: ChatActions
