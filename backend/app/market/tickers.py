"""Ticker symbol normalization, shared by every boundary that accepts a ticker."""

from __future__ import annotations

import re

TICKER_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")  # AAPL, BRK.B, BF-B


class InvalidTickerError(ValueError):
    """Raised when a string is not a plausible ticker symbol."""


def normalize_ticker(raw: str) -> str:
    """Return the canonical (stripped, uppercase) form of a ticker symbol.

    Only the format is checked, not whether the symbol exists. API routes
    should map InvalidTickerError to HTTP 400.
    """
    ticker = (raw or "").strip().upper()
    if not TICKER_RE.fullmatch(ticker):
        raise InvalidTickerError(f"Invalid ticker symbol: {raw!r}")
    return ticker
