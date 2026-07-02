"""Funding-rate history fetch + Parquet cache — the data layer for World-2 carry.

Perpetual swaps exchange a periodic *funding* payment between longs and shorts
(typically every 8h). The backtest engine already accrues funding as a COST; this
module sources the funding RATE as a *signal* series so a strategy can read it
(e.g. "fade extreme funding"). Mirrors ccxt_fetcher's bulk-page + Parquet-cache
pattern, but the payload is a single `funding_rate` column indexed by timestamp.

Cache: data/parquet/<exchange>/<asset>_funding.parquet
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from harness_core.data_service.ccxt_fetcher import PARQUET_DIR, _normalize_symbol, _read_cache, _write_cache
from harness_core.exchanges.ccxt_adapter import UnsupportedVenueError, create_exchange

logger = logging.getLogger(__name__)

FUNDING_STEP_MS = 8 * 3_600_000  # most venues fund every 8h; used only to advance the page cursor


def _funding_cache_path(exchange: str, asset: str) -> Path:
    safe_asset = asset.replace("/", "_").replace(":", "_")
    return PARQUET_DIR / exchange.lower() / f"{safe_asset}_funding.parquet"


def fetch_funding_bulk(
    asset: str,
    *,
    start: datetime,
    end: datetime,
    exchange: str,
) -> pd.DataFrame | None:
    """Drain funding-rate history for the symbol into a Parquet cache and return it.

    Returns a DataFrame indexed by UTC timestamp with one column, `funding_rate`
    (per-interval rate, e.g. 0.0001 = 1bp/8h). None if the venue is unsupported.
    """
    exchange_id = exchange.lower()
    try:
        client = create_exchange(exchange_id).exchange
    except UnsupportedVenueError as e:
        logger.warning(f"funding: unsupported venue {exchange_id}: {e}")
        return None
    if not client.has.get("fetchFundingRateHistory"):
        logger.warning(f"funding: {exchange_id} has no fetchFundingRateHistory")
        return None

    symbol = _normalize_symbol(asset, exchange_id)
    cache_path = _funding_cache_path(exchange_id, asset)
    cached = _read_cache(cache_path)

    since_ms = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000)
    until_ms = int(end.replace(tzinfo=timezone.utc).timestamp() * 1000)

    # Build fetch windows: backfill before the cache, and forward from its end.
    windows: list[tuple[int, int]] = []
    if cached is not None and not cached.empty:
        first_ms = int(cached.index.min().timestamp() * 1000)
        last_ms = int(cached.index.max().timestamp() * 1000)
        if since_ms < first_ms:
            windows.append((since_ms, first_ms))
        fwd = max(since_ms, last_ms + FUNDING_STEP_MS)
        if fwd < until_ms:
            windows.append((fwd, until_ms))
    else:
        windows.append((since_ms, until_ms))

    rows: list[dict] = []
    for win_since, win_until in windows:
        cursor = win_since
        while cursor < win_until:
            try:
                page = client.fetch_funding_rate_history(symbol, since=cursor, limit=200)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"funding page failed at {cursor}: {e}")
                break
            if not page:
                break
            in_win = [r for r in page if r["timestamp"] < win_until]
            rows.extend({"ts": r["timestamp"], "funding_rate": r["fundingRate"]} for r in in_win)
            last_ts = page[-1]["timestamp"]
            nxt = last_ts + FUNDING_STEP_MS
            if nxt <= cursor:
                break
            cursor = nxt
            time.sleep(client.rateLimit / 1000.0)
            if not in_win:
                break

    if not rows:
        return cached

    fetched = pd.DataFrame(rows)
    fetched["ts"] = pd.to_datetime(fetched["ts"], unit="ms", utc=True)
    fetched = fetched.set_index("ts").drop_duplicates()
    fetched.index.name = "timestamp"
    fetched = fetched[["funding_rate"]].astype(float)

    if cached is not None and not cached.empty:
        merged = pd.concat([cached, fetched]).sort_index()
        merged = merged[~merged.index.duplicated(keep="last")]
    else:
        merged = fetched
    _write_cache(cache_path, merged)
    return merged


def get_funding_series(
    asset: str, exchange: str, start: datetime, end: datetime, *, use_cache: bool = True
) -> pd.Series | None:
    """Return the funding_rate series for [start, end], fetching/caching as needed."""
    def _utc(x):
        t = pd.Timestamp(x)
        return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")

    start_ts, end_ts = _utc(start), _utc(end)
    path = _funding_cache_path(exchange, asset)
    cached = _read_cache(path) if use_cache else None
    need = cached is None or cached.empty
    if not need:
        if start_ts < cached.index.min() - pd.Timedelta(days=1) or \
           end_ts > cached.index.max() + pd.Timedelta(days=1):
            need = True
    df = fetch_funding_bulk(asset, start=start, end=end, exchange=exchange) if need else cached
    if df is None or df.empty:
        return None
    s = df["funding_rate"]
    return s[(s.index >= start_ts) & (s.index <= end_ts)]
