"""The chat assistant: prompt construction, action execution and history."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid

from app.llm import Llm, LlmReply, Message, TradeAction, WatchlistAction
from app.market import InvalidTickerError, MarketDataSource, PriceCache, normalize_ticker
from app.portfolio import TradeError, execute_trade, get_portfolio
from app.schemas import ChatActions, ChatResponse, TradeResult, WatchlistResult
from app.watchlist import add_ticker, get_watchlist, remove_ticker, sync_tracked_ticker
from db import USER_ID, utc_now

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 20
MAX_MESSAGE_LENGTH = 4000

UNAVAILABLE_MESSAGE = (
    "Sorry, I couldn't get an answer from the AI service. "
    "Nothing was executed. Please try again in a moment."
)

SYSTEM_PROMPT = """\
You are FinAlly, an AI trading assistant inside a simulated trading workstation. \
The user trades with virtual money.

What you do:
- Analyze portfolio composition, risk concentration and P&L.
- Suggest trades, with brief reasoning.
- Execute trades when the user asks for them or agrees to your suggestion. \
Never trade otherwise: a question or a request for analysis is not an order.
- Manage the watchlist when the user asks, or when a ticker is clearly relevant.

How actions work:
- Every entry in "trades" and "watchlist_changes" is executed immediately after your reply, \
without confirmation. Leave the lists empty if nothing should be executed.
- Watchlist changes run first, then trades, each in the order listed.
- Trades are market orders at the current price. Quantities are shares, up to 4 decimals. \
There is no short selling and no margin.
- Only tickers with a price can be traded. To trade a ticker that is not on the watchlist, \
also add it to the watchlist.
- Check that cash or shares are sufficient before ordering. Failed actions are shown to the \
user, and to you in the next turn.

Be concise and data-driven. Use only the figures provided to you and don't invent prices or news. \
Always respond with valid JSON in the requested format."""


class ChatError(ValueError):
    """The user's message was rejected."""


async def handle_message(
    conn: sqlite3.Connection, cache: PriceCache, source: MarketDataSource, llm: Llm, text: str
) -> ChatResponse:
    """Answer a user message, executing any actions the assistant decides on."""
    text = text.strip()
    if not text:
        raise ChatError("Message must not be empty")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise ChatError(f"Message is longer than {MAX_MESSAGE_LENGTH} characters")

    messages = build_messages(conn, cache, text)
    _store_message(conn, "user", text)
    try:
        reply = await llm(messages)
    except Exception as e:
        logger.error("LLM call failed: %s: %s", type(e).__name__, e)
        reply = LlmReply(message=UNAVAILABLE_MESSAGE)

    actions = ChatActions(
        watchlist_changes=[
            await _change_watchlist(conn, source, change) for change in reply.watchlist_changes
        ],
        trades=[await _trade(conn, cache, source, trade) for trade in reply.trades],
    )
    _store_message(conn, "assistant", reply.message, actions)
    return ChatResponse(message=reply.message, actions=actions)


def build_messages(conn: sqlite3.Connection, cache: PriceCache, text: str) -> list[Message]:
    """The full prompt: instructions, history, current portfolio, new message."""
    context = {
        "portfolio": get_portfolio(conn, cache).model_dump(),
        "watchlist": [item.model_dump() for item in get_watchlist(conn, cache)],
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        *_load_history(conn),
        {"role": "system", "content": f"Current portfolio and prices: {json.dumps(context)}"},
        {"role": "user", "content": text},
    ]


def _load_history(conn: sqlite3.Connection) -> list[Message]:
    """The most recent messages, oldest first, with the outcome of past actions."""
    rows = conn.execute(
        "SELECT role, content, actions FROM chat_messages WHERE user_id = ?"
        " ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (USER_ID, HISTORY_LIMIT),
    ).fetchall()
    messages = []
    for row in reversed(rows):
        messages.append({"role": row["role"], "content": row["content"]})
        if row["actions"] and any(json.loads(row["actions"]).values()):
            messages.append(
                {"role": "system", "content": f"Results of those actions: {row['actions']}"}
            )
    return messages


def _store_message(
    conn: sqlite3.Connection, role: str, content: str, actions: ChatActions | None = None
) -> None:
    conn.execute(
        "INSERT INTO chat_messages (id, user_id, role, content, actions, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            str(uuid.uuid4()),
            USER_ID,
            role,
            content,
            actions.model_dump_json() if actions else None,
            utc_now(),
        ),
    )


async def _change_watchlist(
    conn: sqlite3.Connection, source: MarketDataSource, change: WatchlistAction
) -> WatchlistResult:
    result = WatchlistResult(ticker=change.ticker, action=change.action, status="executed")
    try:
        result.ticker = normalize_ticker(change.ticker)
        if change.action == "add":
            await add_ticker(conn, source, result.ticker)
        elif not await remove_ticker(conn, source, result.ticker):
            result.status = "failed"
            result.error = f"{result.ticker} is not on the watchlist"
    except InvalidTickerError as e:
        result.status = "failed"
        result.error = str(e)
    return result


async def _trade(
    conn: sqlite3.Connection, cache: PriceCache, source: MarketDataSource, order: TradeAction
) -> TradeResult:
    try:
        trade = execute_trade(conn, cache, order.ticker, order.side, order.quantity)
    except (InvalidTickerError, TradeError) as e:
        return TradeResult(**order.model_dump(), status="failed", error=str(e))
    await sync_tracked_ticker(conn, source, trade.ticker)
    return TradeResult(
        ticker=trade.ticker,
        side=trade.side,
        quantity=trade.quantity,
        price=trade.price,
        status="executed",
    )
