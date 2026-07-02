"""OHLCV resampling for non-native timeframes.

Hyperliquid serves: 1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h, 8h, 12h, 1d, 3d, 1w
Bybit also lacks 8m, 7m, 13m. Anything custom (e.g. 10m, 20m) must be derived.

Aggregation rules per OHLCV semantics:
  open   = first
  high   = max
  low    = min
  close  = last
  volume = sum

Two failure modes to be aware of:
  1. **Boundary alignment** — when resampling 1m → 10m we anchor on epoch 00:00 UTC
     so each resampled bar has consistent edges across runs.
  2. **Partial last bar** — if we cut at end_ts mid-bar we drop the partial bar
     to avoid lookahead. The caller can opt to keep it via `include_partial=True`.
"""
from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

# pandas resample rule strings keyed by our internal timeframe label
PANDAS_FREQ = {
    "1m":   "1min",
    "3m":   "3min",
    "5m":   "5min",
    "10m":  "10min",
    "15m":  "15min",
    "30m":  "30min",
    "1h":   "1h",
    "2h":   "2h",
    "4h":   "4h",
    "6h":   "6h",
    "8h":   "8h",
    "12h":  "12h",
    "1d":   "1D",
    "3d":   "3D",
    "1w":   "1W",
}


def resample_ohlcv(
    df: pd.DataFrame,
    target_timeframe: str,
    *,
    include_partial: bool = False,
) -> pd.DataFrame:
    """Aggregate higher-frequency OHLCV bars into `target_timeframe`.

    Args:
        df: DataFrame indexed by UTC datetime with open/high/low/close/volume cols.
        target_timeframe: One of PANDAS_FREQ keys.
        include_partial: If True, keep a possibly-incomplete final bar (last
            timestamp may be inside an open period). Default False to avoid
            lookahead in backtests.

    Returns:
        Resampled DataFrame, same column shape, fewer rows. Empty rows are dropped.

    Raises:
        ValueError if `target_timeframe` is not in PANDAS_FREQ.
    """
    if target_timeframe not in PANDAS_FREQ:
        raise ValueError(f"Cannot resample to unsupported timeframe: {target_timeframe}")
    if df is None or df.empty:
        return df

    if not isinstance(df.index, pd.DatetimeIndex):
        df = df.copy()
        df.index = pd.to_datetime(df.index, utc=True)

    if df.index.tz is None:
        df = df.tz_localize("UTC")

    rule = PANDAS_FREQ[target_timeframe]
    agg = (
        df.resample(rule, label="left", closed="left", origin="epoch")
        .agg({
            "open":   "first",
            "high":   "max",
            "low":    "min",
            "close":  "last",
            "volume": "sum",
        })
        .dropna(subset=["open", "high", "low", "close"])
    )

    if not include_partial and not agg.empty:
        # Drop the last bar if its right edge extends beyond the source's last ts —
        # i.e. the bar is still being formed.
        last_bar_left = agg.index[-1]
        bar_span_ms = pd.Timedelta(rule).total_seconds() * 1000
        last_bar_right = last_bar_left + pd.Timedelta(milliseconds=bar_span_ms)
        source_last = df.index[-1] + pd.Timedelta(milliseconds=1)
        if last_bar_right > source_last:
            agg = agg.iloc[:-1]

    agg.index.name = "timestamp"
    return agg
