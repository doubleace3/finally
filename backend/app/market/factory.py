"""Factory for creating market data sources."""

from __future__ import annotations

import logging
import math
import os

from .cache import PriceCache
from .interface import MarketDataSource
from .massive_client import MODES, MassiveDataSource
from .simulator import SimulatorDataSource

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 15.0


def create_market_data_source(price_cache: PriceCache) -> MarketDataSource:
    """Create the appropriate market data source based on environment variables.

    - MASSIVE_API_KEY set and non-empty → MassiveDataSource (real market data)
    - Otherwise → SimulatorDataSource (GBM simulation)

    Optional Massive settings (invalid values fall back to the default):
    - MASSIVE_POLL_INTERVAL: seconds between snapshot polls (default 15)
    - MASSIVE_MODE: auto (default), snapshot or eod

    Returns an unstarted source. Caller must await source.start(tickers).
    """
    api_key = os.environ.get("MASSIVE_API_KEY", "").strip()

    if api_key:
        logger.info("Market data source: Massive API (real data)")
        return MassiveDataSource(
            api_key=api_key,
            price_cache=price_cache,
            poll_interval=_poll_interval_from_env(),
            mode=_mode_from_env(),
        )
    else:
        logger.info("Market data source: GBM Simulator")
        return SimulatorDataSource(price_cache=price_cache)


def _poll_interval_from_env() -> float:
    raw = os.environ.get("MASSIVE_POLL_INTERVAL", "").strip()
    if not raw:
        return DEFAULT_POLL_INTERVAL
    try:
        interval = float(raw)
    except ValueError:
        interval = 0.0
    if not (math.isfinite(interval) and interval > 0):
        logger.warning("Ignoring invalid MASSIVE_POLL_INTERVAL: %r", raw)
        return DEFAULT_POLL_INTERVAL
    return interval


def _mode_from_env() -> str:
    mode = os.environ.get("MASSIVE_MODE", "").strip().lower() or "auto"
    if mode not in MODES:
        logger.warning("Ignoring invalid MASSIVE_MODE: %r", mode)
        return "auto"
    return mode
