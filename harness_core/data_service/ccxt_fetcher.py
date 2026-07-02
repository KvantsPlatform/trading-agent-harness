from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from harness_core.config import DATA_DIR
from harness_core.exchanges.ccxt_adapter import (
    VENUE_REGISTRY,
    UnsupportedVenueError,
    create_exchange,
    get_venue_config,
    normalize_symbol as _adapter_normalize_symbol,
)

logger = logging.getLogger(__name__)

PARQUET_DIR = DATA_DIR / "parquet"
PARQUET_DIR.mkdir(parents=True, exist_ok=True)

# Built from the unified CCXT adapter registry for backward compat.
NATIVE_TIMEFRAMES: dict[str, set[str]] = {
    cfg.venue_id: set(cfg.native_timeframes) for cfg in VENUE_REGISTRY.values()
}


def _coerce_utc_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise TypeError(f"expected datetime or ISO string, got {type(value).__name__}")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

TIMEFRAME_MS = {
    "1m":   60_000,
    "3m":   180_000,
    "5m":   300_000,
    "10m":  600_000,
    "15m":  900_000,
    "30m":  1_800_000,
    "1h":   3_600_000,
    "2h":   7_200_000,
    "4h":   14_400_000,
    "6h":   21_600_000,
    "8h":   28_800_000,
    "12h":  43_200_000,
    "1d":   86_400_000,
    "3d":   259_200_000,
    "1w":   604_800_000,
}


def _get_native_timeframes(exchange: str) -> frozenset[str]:
    """Read native timeframes from the unified exchange registry."""
    cfg = get_venue_config(exchange.lower())
    if cfg is not None:
        return cfg.native_timeframes
    return frozenset({"1m", "5m", "15m", "1h", "4h", "1d"})  # safe default


def is_native_timeframe(exchange: str, timeframe: str) -> bool:
    """Return True if the venue serves this TF directly. Otherwise we resample."""
    return timeframe in _get_native_timeframes(exchange)


def base_timeframe_for(exchange: str, timeframe: str) -> str:
    """Pick the smallest native TF we can resample from to produce `timeframe`.

    Rule: pick the largest native TF that divides evenly into the target.
    Fall back to 1m if no clean divisor exists.
    """
    if is_native_timeframe(exchange, timeframe):
        return timeframe
    target_ms = TIMEFRAME_MS.get(timeframe)
    if target_ms is None:
        return "1m"
    natives = _get_native_timeframes(exchange)
    candidates = sorted(
        [tf for tf in natives if TIMEFRAME_MS.get(tf, 0) <= target_ms and target_ms % TIMEFRAME_MS.get(tf, 1) == 0],
        key=lambda tf: TIMEFRAME_MS.get(tf, 0),
        reverse=True,
    )
    return candidates[0] if candidates else "1m"


def _normalize_symbol(asset: str, exchange: str) -> str:
    """Convert internal asset format to CCXT exchange-specific.

    Delegates to the unified exchange adapter for settlement-currency
    rewriting (USDT ↔ USDC).
    """
    return _adapter_normalize_symbol(asset, exchange)


def _cache_path(exchange: str, asset: str, timeframe: str) -> Path:
    safe_asset = asset.replace("/", "_").replace(":", "_")
    return PARQUET_DIR / exchange / f"{safe_asset}_{timeframe}.parquet"


def _read_cache(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path)
        if df.empty:
            return None
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index, utc=True)
        return df
    except Exception as e:
        logger.warning(f"Failed to read cache {path}: {e}")
        return None


def _write_cache(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)


def fetch_ohlcv_bulk(
    asset: str,
    timeframe: str,
    *,
    start: datetime,
    end: datetime,
    exchange: str,
    progress: callable | None = None,
) -> pd.DataFrame | None:
    """Fetch the maximum available history. Pages through CCXT and persists to Parquet.

    Different from fetch_ohlcv (which is a single best-effort fetch): this drains
    the exchange's history for the symbol/timeframe with no max-page cap.
    """
    exchange_id = exchange.lower()
    try:
        ex_client = create_exchange(exchange_id)
        client = ex_client.exchange
    except UnsupportedVenueError as e:
        logger.warning(f"Failed to create CCXT client {exchange_id}: {e}")
        return None

    symbol = _normalize_symbol(asset, exchange_id)
    cache_path = _cache_path(exchange_id, asset, timeframe)
    cached = _read_cache(cache_path)

    timeframe_ms = TIMEFRAME_MS[timeframe]
    requested_since_ms = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000)
    until_ms = int(end.replace(tzinfo=timezone.utc).timestamp() * 1000)

    # Build a list of (since, until) windows to fetch.
    # Forward window: from cache.last_ts onward (or from start if no cache).
    # Backward window: from start to cache.first_ts (when cache starts AFTER our start).
    windows: list[tuple[int, int]] = []
    if cached is not None and not cached.empty:
        first_cached_ms = int(cached.index.min().timestamp() * 1000)
        last_cached_ms = int(cached.index.max().timestamp() * 1000)
        if requested_since_ms < first_cached_ms:
            windows.append((requested_since_ms, first_cached_ms))
        forward_since = max(requested_since_ms, last_cached_ms + timeframe_ms)
        if forward_since < until_ms:
            windows.append((forward_since, until_ms))
    else:
        windows.append((requested_since_ms, until_ms))

    all_rows: list[list[Any]] = []
    page_count = 0
    for since_ms, win_until in windows:
        cursor = since_ms
        while cursor < win_until:
            try:
                page = client.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=1000)
            except Exception as e:
                logger.warning(f"bulk fetch page failed at cursor {cursor}: {e}")
                break
            if not page:
                break
            page_in_window = [b for b in page if b[0] < win_until]
            all_rows.extend(page_in_window)
            last_page_ts = page[-1][0]
            cursor = last_page_ts + timeframe_ms
            page_count += 1
            if progress and page_count % 5 == 0:
                try:
                    progress({"pages": page_count, "rows": len(all_rows), "last_ts": last_page_ts})
                except Exception:
                    pass
            time.sleep(client.rateLimit / 1000.0)
            if not page_in_window:
                break

    if not all_rows:
        return cached

    fetched = pd.DataFrame(all_rows, columns=["ts", "open", "high", "low", "close", "volume"])
    fetched["ts"] = pd.to_datetime(fetched["ts"], unit="ms", utc=True)
    fetched = fetched.set_index("ts").drop_duplicates()
    fetched.index.name = "timestamp"

    if cached is not None and not cached.empty:
        merged = pd.concat([cached, fetched]).sort_index()
        merged = merged[~merged.index.duplicated(keep="last")]
    else:
        merged = fetched

    _write_cache(cache_path, merged)
    return merged


def cached_coverage(asset: str, timeframe: str, exchange: str) -> dict[str, Any] | None:
    """Return current cache coverage for a symbol so the UI can show what's stored."""
    path = _cache_path(exchange, asset, timeframe)
    df = _read_cache(path)
    if df is None or df.empty:
        return {"asset": asset, "timeframe": timeframe, "exchange": exchange, "rows": 0, "first": None, "last": None, "size_kb": 0}
    return {
        "asset": asset,
        "timeframe": timeframe,
        "exchange": exchange,
        "rows": int(len(df)),
        "first": df.index.min().isoformat(),
        "last": df.index.max().isoformat(),
        "size_kb": int(path.stat().st_size / 1024) if path.exists() else 0,
    }


def fetch_ohlcv(
    asset: str,
    timeframe: str,
    start: datetime | str,
    end: datetime | str,
    exchange: str = "bybit",
    use_cache: bool = True,
) -> pd.DataFrame | None:
    """Fetch OHLCV via CCXT with Parquet caching.

    For native timeframes: fetches directly from the exchange.
    For non-native timeframes (e.g. 10m on Hyperliquid): fetches the largest
    native TF that divides evenly into the target, then resamples locally.
    Both paths use Parquet caches keyed by the *requested* timeframe so the
    second call is fast.

    Returns None on any error so the caller can fall back to synthetic data.
    """
    # Normalise the requested window to TZ-aware UTC so downstream comparisons
    # against the (always TZ-aware) cache index don't blow up on naive inputs.
    start = _coerce_utc_datetime(start)
    end = _coerce_utc_datetime(end)

    # Cache lookup is by REQUESTED timeframe, so resampled output also caches.
    cache_path = _cache_path(exchange, asset, timeframe)
    cached = _read_cache(cache_path) if use_cache else None

    # Early-return only when the cache fully covers the requested window on
    # BOTH sides. Previous bug: the check was last_ts >= end only — so a user
    # who extended the start date earlier than the cached first_ts would get
    # silently truncated data (oldest trade = previous run's start). Extending
    # forward, only forward, was the only direction that worked.
    if cached is not None and not cached.empty:
        first_ts = cached.index.min()
        last_ts = cached.index.max()
        if first_ts <= start and last_ts >= end:
            return cached.loc[start:end].copy()

    if not is_native_timeframe(exchange, timeframe):
        # Non-native: pull the base TF, resample, cache the resampled output.
        from harness_core.data_service.resampler import resample_ohlcv

        base_tf = base_timeframe_for(exchange, timeframe)
        logger.info(
            f"{exchange} {timeframe} is not native — fetching {base_tf} and resampling locally."
        )
        base_df = fetch_ohlcv(asset, base_tf, start, end, exchange=exchange, use_cache=use_cache)
        if base_df is None or base_df.empty:
            return cached if cached is not None else None
        try:
            resampled = resample_ohlcv(base_df, timeframe)
        except Exception as e:
            logger.warning(f"Resample {base_tf} → {timeframe} failed: {e}")
            return cached if cached is not None else None
        if resampled is None or resampled.empty:
            return cached if cached is not None else None
        if cached is not None and not cached.empty:
            merged = pd.concat([cached, resampled]).sort_index()
            merged = merged[~merged.index.duplicated(keep="last")]
        else:
            merged = resampled
        if use_cache:
            _write_cache(cache_path, merged)
        return merged.loc[start:end].copy()

    # Native TF: figure out which gap windows we need to fetch, then drain
    # each one through CCXT pagination. Two-window logic mirrors
    # fetch_ohlcv_bulk so that both forward AND backward gaps get filled when
    # the user changes the requested range vs what's already cached.
    try:
        ex_client = create_exchange(exchange)
        client = ex_client.exchange
    except UnsupportedVenueError as e:
        logger.warning(f"Failed to create CCXT client {exchange}: {e}")
        return cached if cached is not None else None

    symbol = _normalize_symbol(asset, exchange)
    timeframe_ms = TIMEFRAME_MS[timeframe]
    requested_since_ms = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000)
    requested_until_ms = int(end.replace(tzinfo=timezone.utc).timestamp() * 1000)

    # Build the list of (since, until) gap windows we need to fetch from CCXT.
    # When the cache is empty, just one window covering the full request.
    # When the cache exists, fetch only what's missing on either side.
    windows: list[tuple[int, int]] = []
    if cached is not None and not cached.empty:
        first_cached_ms = int(cached.index.min().timestamp() * 1000)
        last_cached_ms = int(cached.index.max().timestamp() * 1000)
        # Backward window: requested start is older than what we have cached.
        # This is the missing case that caused "extending duration shows old
        # cached data" — we now actually go fetch the historical bars.
        if requested_since_ms < first_cached_ms:
            windows.append((requested_since_ms, first_cached_ms))
        # Forward window: requested end is newer than what we have cached.
        forward_since = max(requested_since_ms, last_cached_ms + timeframe_ms)
        if forward_since < requested_until_ms:
            windows.append((forward_since, requested_until_ms))
    else:
        windows.append((requested_since_ms, requested_until_ms))

    all_rows: list[list[Any]] = []
    page_count = 0
    max_pages = 500
    try:
        for win_since, win_until in windows:
            cursor = win_since
            while cursor < win_until and page_count < max_pages:
                page = client.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=1000)
                if not page:
                    break
                # Trim any rows the exchange returned past our window — some
                # exchanges over-return on small `since` values.
                rows_in_window = [b for b in page if b[0] < win_until]
                all_rows.extend(rows_in_window)
                last_page_ts = page[-1][0]
                cursor = last_page_ts + timeframe_ms
                page_count += 1
                time.sleep(client.rateLimit / 1000.0)
                if not rows_in_window:
                    break
    except Exception as e:
        logger.warning(f"CCXT fetch failed: {e}")
        return cached if cached is not None else None

    if not all_rows:
        # No new bars fetched. If the cache covers the request even partially,
        # return the slice — caller decides whether the coverage is acceptable.
        return cached.loc[start:end].copy() if cached is not None and not cached.empty else None

    fetched = pd.DataFrame(all_rows, columns=["ts", "open", "high", "low", "close", "volume"])
    fetched["ts"] = pd.to_datetime(fetched["ts"], unit="ms", utc=True)
    fetched = fetched.set_index("ts").drop_duplicates()
    fetched.index.name = "timestamp"

    if cached is not None and not cached.empty:
        merged = pd.concat([cached, fetched]).sort_index()
        merged = merged[~merged.index.duplicated(keep="last")]
    else:
        merged = fetched

    if use_cache:
        _write_cache(cache_path, merged)

    return merged.loc[start:end].copy()
