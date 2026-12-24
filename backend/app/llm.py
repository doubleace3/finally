"""LLM access: the structured reply format, the real model and the test mock."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas import Side

MODEL = "openrouter/openai/gpt-oss-120b"
EXTRA_BODY = {"provider": {"order": ["cerebras"]}}
TIMEOUT = 30.0

Message = dict[str, str]  # {"role": ..., "content": ...}


class TradeAction(BaseModel):
    ticker: str
    side: Side
    quantity: float = Field(allow_inf_nan=False)


class WatchlistAction(BaseModel):
    ticker: str
    action: Literal["add", "remove"]


class LlmReply(BaseModel):
    """What the model must answer with (structured output)."""

    message: str
    trades: list[TradeAction] = []
    watchlist_changes: list[WatchlistAction] = []

    @field_validator("trades", "watchlist_changes", mode="before")
    @classmethod
    def _none_is_empty(cls, value: object) -> object:
        return [] if value is None else value


Llm = Callable[[list[Message]], Awaitable[LlmReply]]


def create_llm() -> Llm:
    """Select the mock if LLM_MOCK is "true", otherwise the real model."""
    if os.environ.get("LLM_MOCK", "").strip().lower() == "true":
        return mock_llm
    return call_llm


async def call_llm(messages: list[Message]) -> LlmReply:
    """Ask the model. Raises on connection errors, timeouts and malformed replies."""
    async with asyncio.timeout(TIMEOUT):
        content = await asyncio.to_thread(_complete, messages)
    return LlmReply.model_validate_json(content)


def _complete(messages: list[Message]) -> str:
    # LiteLLM takes seconds to import, so only load it when it is really needed.
    # By default it also downloads a price list on import, which we don't use.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    from litellm import completion

    response = completion(
        model=MODEL,
        messages=messages,
        response_format=LlmReply,
        reasoning_effort="low",
        extra_body=EXTRA_BODY,
        timeout=TIMEOUT,
    )
    return response.choices[0].message.content or ""


async def mock_llm(messages: list[Message]) -> LlmReply:
    """Deterministic replies for tests. The rules are listed in PLAN.md section 9."""
    text = messages[-1]["content"].lower()
    if "buy" in text:
        return LlmReply(
            message="Mock: buying 1 share of AAPL.",
            trades=[TradeAction(ticker="AAPL", side="buy", quantity=1)],
        )
    if "sell" in text:
        return LlmReply(
            message="Mock: selling 1 share of AAPL.",
            trades=[TradeAction(ticker="AAPL", side="sell", quantity=1)],
        )
    if "watch" in text:
        return LlmReply(
            message="Mock: adding PYPL to your watchlist.",
            watchlist_changes=[WatchlistAction(ticker="PYPL", action="add")],
        )
    return LlmReply(message="Mock: your portfolio looks fine.")
