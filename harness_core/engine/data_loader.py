from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from hashlib import sha256

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

TIMEFRAME_MINUTES = {
    "1m":   1,
    "3m":   3,
    "5m":   5,
    "10m":  10,
    "15m":  15,
    "30m":  30,
    "1h":   60,
    "2h":   120,
    "4h":   240,
    "6h":   360,
    "8h":   480,
    "12h":  720,
    "1d":   1440,
    "3d":   4320,
    "1w":   10080,
}

BASE_PRICES = {
    "BTC/USDT:USDT": 45000.0,
    "ETH/USDT:USDT": 2500.0,
    "SOL/USDT:USDT": 120.0,
    "DOGE/USDT:USDT": 0.12,
    "AVAX/USDT:USDT": 32.0,
    "LINK/USDT:USDT": 14.0,
    "ARB/USDT:USDT": 1.8,
    "OP/USDT:USDT": 2.5,
}


def generate_synthetic_ohlcv(
    asset: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    seed: int = 42,
) -> pd.DataFrame:
    """Deterministic synthetic OHLCV used until a real data source is wired in.

    Produces a GBM price series with volatility clustering and occasional shocks.
    Returns a DataFrame with datetime index (UTC) and columns open/high/low/close/volume.
    """
    mins = TIMEFRAME_MINUTES[timeframe]
    freq = f"{mins}min"
    idx = pd.date_range(start=start, end=end, freq=freq, tz="UTC", inclusive="left")
    n = len(idx)
    if n == 0:
        raise ValueError("Empty date range")

    asset_seed = int.from_bytes(sha256(asset.encode("utf-8")).digest()[:4], "big") % 10_000
    rng = np.random.default_rng(seed + asset_seed)
    base_price = BASE_PRICES.get(asset, 100.0)

    annual_vol = 0.75
    step = (mins / 60) / (365 * 24)
    vol = annual_vol * np.sqrt(step)
    drift = 0.15 * step

    vol_series = vol * (1 + 0.5 * rng.standard_normal(n).cumsum() / np.sqrt(n))
    vol_series = np.abs(vol_series)
    shocks = rng.standard_normal(n) * vol_series + drift
    shock_idx = rng.choice(n, size=max(1, n // 500), replace=False)
    shocks[shock_idx] += rng.standard_normal(len(shock_idx)) * vol * 5

    log_prices = np.log(base_price) + shocks.cumsum()
    closes = np.exp(log_prices)

    opens = np.roll(closes, 1)
    opens[0] = base_price
    intra_vol = np.abs(rng.standard_normal(n)) * closes * vol * 0.6
    highs = np.maximum(opens, closes) + intra_vol
    lows = np.maximum(np.minimum(opens, closes) - intra_vol, 0.0001)
    volumes = (np.abs(rng.standard_normal(n)) * 1_000_000 + 500_000) / closes

    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=idx,
    )
    df.index.name = "timestamp"
    return df


def sanitize_ohlcv_wicks(
    df: pd.DataFrame, max_wick_pct: float = 0.20
) -> tuple[pd.DataFrame, int]:
    """Clamp egregious single-bar high/low spikes in historical OHLCV.

    Why this exists — the backtest-vs-live divergence it fixes:
    A bad print in historical 1m data (e.g. a DOGE bar wicking to 0.08 while the
    body sits at ~0.11) is a near-certain data error. The backtest checks
    stop-loss / take-profit INTRA-BAR against bar.high / bar.low, so one phantom
    wick fires a stop that the LIVE real-time feed never saw — and, for
    ATR-based stops, the same spike inflates ATR and blows the stop wide. The
    result is catastrophic stop fills (−25% in one bar) that make a backtest
    look nothing like the live deployment of the same strategy.

    Safety contract: this ONLY clamps `high` / `low`; `open`, `close`, and
    `volume` are preserved untouched. So close-based indicators, every signal,
    PnL on signal/flip exits, and buy&hold are PROVABLY unchanged — the only
    behaviour affected is whether a phantom wick trips an intra-bar SL/TP, which
    is exactly the bug. A wick is "egregious" only if it overshoots the bar's
    own body (max/min of open, close) by more than ``max_wick_pct`` (default
    20%); a real 1m bar on a liquid pair effectively never does this with an
    intact body, so legitimate volatility is left alone.

    Returns ``(clean_df, n_clamped)``.
    """
    if df is None or df.empty:
        return df, 0
    cols = {"open", "high", "low", "close"}
    if not cols.issubset(df.columns):
        return df, 0
    o = df["open"].astype(float)
    c = df["close"].astype(float)
    h = df["high"].astype(float)
    lo = df["low"].astype(float)
    body_hi = np.maximum(o, c)
    body_lo = np.minimum(o, c)
    hi_cap = body_hi * (1.0 + max_wick_pct)
    lo_cap = body_lo * (1.0 - max_wick_pct)
    bad_hi = h > hi_cap
    bad_lo = lo < lo_cap
    n = int(bad_hi.sum()) + int(bad_lo.sum())
    if n == 0:
        return df, 0
    out = df.copy()
    out.loc[bad_hi, "high"] = hi_cap[bad_hi]
    out.loc[bad_lo, "low"] = lo_cap[bad_lo]
    return out, n


def load_ohlcv(
    asset: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    exchange: str = "bybit",
    seed: int = 42,
) -> tuple[pd.DataFrame, str]:
    """Load OHLCV. Try real data via CCXT first; fall back to synthetic.

    Returns (df, source) where source is one of:
      - "ccxt"               — real exchange data via CCXT
      - "synthetic"          — synthetic GBM fallback (not real prices)
      - "synthetic_forced"   — synthetic because KVANTS_FORCE_SYNTHETIC=1
      - "synthetic_fallback_<reason>" — synthetic because CCXT failed (logged)
    """
    if os.getenv("KVANTS_FORCE_SYNTHETIC", "").lower() in {"1", "true", "yes"}:
        return generate_synthetic_ohlcv(asset, timeframe, start, end, seed=seed), "synthetic_forced"

    # Geo-block fallback chain. Render's US datacenter is blocked by Bybit
    # (CloudFront 403) and Binance (451). OKX, Kraken, Coinbase, Bitfinex,
    # Bitget, Gate, and Huobi all serve from US. We try the requested
    # exchange first, then fall through to OKX as the canonical fallback.
    fallback_chain = [exchange]
    if exchange not in {"okx"}:
        fallback_chain.append("okx")

    try:
        from harness_core.data_service.ccxt_fetcher import fetch_ohlcv

        for venue in fallback_chain:
            real = fetch_ohlcv(asset, timeframe, start, end, exchange=venue)
            if real is not None and not real.empty:
                source = "ccxt" if venue == exchange else f"ccxt_fallback_{venue}_from_{exchange}"
                # De-spike phantom wicks so a single bad historical bar can't
                # fire an intra-bar SL/TP the live feed never saw. Close-
                # preserving: signals/returns/buy&hold are unaffected.
                real, n_clamped = sanitize_ohlcv_wicks(real)
                if n_clamped:
                    logger.warning(
                        "[data] clamped %d anomalous wick(s) (>20%% beyond bar body) "
                        "for %s on %s %s — likely bad historical prints; these would "
                        "otherwise trip phantom intra-bar stops in backtest.",
                        n_clamped, asset, venue, timeframe,
                    )
                    source = f"{source}_wickclamp{n_clamped}"
                return real, source
            logger.warning(
                f"CCXT returned empty for {asset} on {venue} {timeframe} — trying next venue"
            )
        return generate_synthetic_ohlcv(asset, timeframe, start, end, seed=seed), "synthetic_fallback_empty_ccxt"
    except Exception as e:
        logger.warning(f"CCXT path failed for {asset} on {exchange}: {e}")
        return generate_synthetic_ohlcv(asset, timeframe, start, end, seed=seed), f"synthetic_fallback_{type(e).__name__}"


def parse_iso(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def bar_spec_from_timeframe(timeframe: str) -> tuple[int, str]:
    """Map our TF string to a NautilusTrader (step, unit) BarType spec."""
    mapping = {
        "1m":  (1, "MINUTE"),
        "3m":  (3, "MINUTE"),
        "5m":  (5, "MINUTE"),
        "10m": (10, "MINUTE"),
        "15m": (15, "MINUTE"),
        "30m": (30, "MINUTE"),
        "1h":  (1, "HOUR"),
        "2h":  (2, "HOUR"),
        "4h":  (4, "HOUR"),
        "6h":  (6, "HOUR"),
        "8h":  (8, "HOUR"),
        "12h": (12, "HOUR"),
        "1d":  (1, "DAY"),
        "3d":  (3, "DAY"),
        "1w":  (1, "WEEK"),
    }
    if timeframe not in mapping:
        raise ValueError(f"Unsupported timeframe: {timeframe}. Supported: {sorted(mapping)}")
    return mapping[timeframe]
