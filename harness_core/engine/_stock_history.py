"""Read-only stock-history cache shim for the standalone harness.

The product backend fetches US-equity bars from Alpaca and persists them as
parquet files (``app.data_service.alpaca_stock_history``). The standalone
harness does NOT ship the Alpaca fetcher — it only knows how to *read* a
cache laid out the same way. ``stock_cache_path`` and the ``_normalize_*``
helpers below are copied verbatim from the product module so cached parquet
written by an Alpaca-wired build resolves to identical paths here.

Place pre-fetched parquet under ``$HARNESS_DATA_DIR/stock-cache`` (default
``~/.trading-agent-harness/stock-cache``) using the same directory scheme:
``stocks/<source>/<SYMBOL>/<type>/<timeframe>/<feed>/<adjustment>/<session>.parquet``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from harness_core.config import DATA_DIR


STOCK_CACHE_ROOT = DATA_DIR / "stock-cache"
STOCK_CACHE_ROOT.mkdir(parents=True, exist_ok=True)


def stock_cache_path(
    *,
    root: Path | None = None,
    source: str,
    symbol: str,
    timeframe: str,
    data_type: str,
    feed: str,
    adjustment_mode: str,
    extended_hours: bool,
) -> Path:
    cache_root = root or STOCK_CACHE_ROOT
    normalized_symbol = _normalize_symbol(symbol)
    normalized_timeframe = _normalize_timeframe(data_type, timeframe)
    normalized_type = _normalize_data_type(data_type)
    normalized_feed = _normalize_component(feed, fallback="iex")
    normalized_adjustment = _normalize_adjustment_mode(normalized_type, adjustment_mode)
    session = "extended" if extended_hours else "regular"
    return (
        Path(cache_root)
        / "stocks"
        / _normalize_component(source, fallback="alpaca")
        / normalized_symbol
        / normalized_type
        / normalized_timeframe
        / normalized_feed
        / normalized_adjustment
        / f"{session}.parquet"
    )


def _normalize_symbol(symbol: str) -> str:
    value = str(symbol or "").strip().upper()
    if not value:
        raise ValueError("symbol is required")
    return value


def _normalize_data_type(data_type: str) -> str:
    value = str(data_type or "").strip().lower()
    if value not in {"bar", "quote", "trade"}:
        raise ValueError("data_type must be one of: bar, quote, trade")
    return value


def _normalize_timeframe(data_type: str, timeframe: str) -> str:
    candidate = str(timeframe or "").strip()
    if data_type == "bar":
        if not candidate:
            raise ValueError("timeframe is required for bar backfills")
        return candidate
    return candidate or "tick"


def _normalize_adjustment_mode(data_type: str, adjustment_mode: str) -> str:
    candidate = str(adjustment_mode or "").strip().lower()
    if data_type != "bar":
        return candidate or "none"
    return candidate or "raw"


def _normalize_component(value: str, *, fallback: str) -> str:
    cleaned = str(value or fallback).strip()
    return cleaned or fallback



def run_backfill_job(*args: Any, **kwargs: Any) -> Any:
    """Not available in the standalone harness."""
    raise RuntimeError(
        "stock data fetching requires an Alpaca-wired build — not included in "
        "the standalone harness; place cached parquet under "
        f"{STOCK_CACHE_ROOT} (stocks/<source>/<SYMBOL>/<type>/<timeframe>/"
        "<feed>/<adjustment>/<session>.parquet)"
    )
