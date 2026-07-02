from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd


TIMEFRAME_HOURS = {"1m": 1 / 60, "5m": 5 / 60, "15m": 0.25, "1h": 1.0, "4h": 4.0, "1d": 24.0}


def generate_synthetic_ohlcv(
    asset: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    seed: int = 42,
) -> pd.DataFrame:
    """Deterministic synthetic OHLCV series.

    Used when real exchange data isn't available. Produces a realistic-looking
    GBM with volatility clustering and occasional shocks so backtests
    are meaningful for demo purposes.
    """
    tf_h = TIMEFRAME_HOURS[timeframe]
    minutes = int(tf_h * 60)
    freq = f"{minutes}min"
    idx = pd.date_range(start=start, end=end, freq=freq, tz="UTC", inclusive="left")
    n = len(idx)
    if n == 0:
        raise ValueError("Empty date range")

    rng = np.random.default_rng(seed + hash(asset) % 10_000)

    base_price = {
        "BTC/USDT:USDT": 45000.0,
        "ETH/USDT:USDT": 2500.0,
        "SOL/USDT:USDT": 120.0,
        "DOGE/USDT:USDT": 0.12,
        "AVAX/USDT:USDT": 32.0,
        "LINK/USDT:USDT": 14.0,
        "ARB/USDT:USDT": 1.8,
        "OP/USDT:USDT": 2.5,
    }.get(asset, 100.0)

    annual_vol = 0.75
    step = tf_h / (365 * 24)
    vol = annual_vol * np.sqrt(step)
    drift = 0.15 * step

    vol_series = vol * (1 + 0.5 * rng.standard_normal(n).cumsum() / np.sqrt(n))
    vol_series = np.abs(vol_series)
    shocks = rng.standard_normal(n) * vol_series + drift

    shock_idx = rng.choice(n, size=max(1, n // 500), replace=False)
    shocks[shock_idx] += rng.standard_normal(len(shock_idx)) * vol * 5

    log_returns = shocks
    log_prices = np.log(base_price) + log_returns.cumsum()
    closes = np.exp(log_prices)

    intra_vol = np.abs(rng.standard_normal(n)) * closes * vol * 0.6
    opens = np.roll(closes, 1)
    opens[0] = base_price
    highs = np.maximum(opens, closes) + intra_vol
    lows = np.minimum(opens, closes) - intra_vol
    lows = np.maximum(lows, 0.0001)
    volumes = np.abs(rng.standard_normal(n)) * 1_000_000 + 500_000

    df = pd.DataFrame(
        {
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume_base": volumes / closes,
            "volume_quote": volumes,
        },
        index=idx,
    )
    df.index.name = "timestamp"
    return df


def generate_synthetic_funding(
    asset: str,
    start: datetime,
    end: datetime,
    exchange: str = "bybit",
    seed: int = 42,
) -> pd.DataFrame:
    payments_per_day = 24 if exchange == "hyperliquid" else 3
    hours_between = 24 // payments_per_day
    idx = pd.date_range(start=start, end=end, freq=f"{hours_between}h", tz="UTC", inclusive="left")
    rng = np.random.default_rng(seed + hash(asset) % 10_000 + 1)
    rate = rng.standard_normal(len(idx)) * 0.0001
    rate = np.clip(rate, -0.0075, 0.0075)
    return pd.DataFrame({"rate": rate, "annualised": rate * payments_per_day * 365}, index=idx)


def parse_iso(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt
