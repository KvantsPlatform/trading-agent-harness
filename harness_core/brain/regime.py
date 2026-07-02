from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

REGIMES = ["bull_trending", "bear_trending", "high_vol_meanrev", "low_vol_range", "crisis"]


@dataclass
class RegimeReading:
    regime: str
    vol_annualised: float
    trend_strength: float
    return_persistence: float
    return_60bar: float
    confidence: float

    def to_dict(self) -> dict:
        return self.__dict__


def detect_regime(df: pd.DataFrame, lookback: int = 60) -> RegimeReading:
    """Classify the most recent bar's regime from price history.

    Uses three orthogonal signals:
      1. Realised volatility (annualised stdev of log returns)
      2. Trend strength (slope of price normalised by ATR)
      3. Return persistence (autocorrelation of returns)
    Plus a 60-bar return for direction.
    """
    if len(df) < lookback:
        return RegimeReading(
            regime="unknown",
            vol_annualised=0.0,
            trend_strength=0.0,
            return_persistence=0.0,
            return_60bar=0.0,
            confidence=0.0,
        )

    window = df.tail(lookback).copy()
    closes = window["close"].astype(float).values
    log_ret = np.diff(np.log(closes))
    if len(log_ret) < 2:
        return RegimeReading("unknown", 0.0, 0.0, 0.0, 0.0, 0.0)

    bars_per_year = _bars_per_year_from_index(window.index)
    vol_ann = float(np.std(log_ret) * np.sqrt(bars_per_year))

    x = np.arange(len(closes))
    slope, intercept = np.polyfit(x, closes, 1)
    atr = _atr(window, period=min(14, lookback - 1))
    trend = float(slope / atr) if atr > 0 else 0.0

    if len(log_ret) >= 4:
        persistence = float(np.corrcoef(log_ret[:-1], log_ret[1:])[0, 1])
        if np.isnan(persistence):
            persistence = 0.0
    else:
        persistence = 0.0

    ret_60 = float((closes[-1] / closes[0]) - 1)

    crisis_threshold = 1.5
    if vol_ann > crisis_threshold:
        regime = "crisis"
    elif vol_ann > 0.6 and abs(trend) < 0.5:
        regime = "high_vol_meanrev"
    elif trend > 0.5 and ret_60 > 0.02:
        regime = "bull_trending"
    elif trend < -0.5 and ret_60 < -0.02:
        regime = "bear_trending"
    else:
        regime = "low_vol_range"

    confidence = min(1.0, len(window) / lookback)
    return RegimeReading(
        regime=regime,
        vol_annualised=vol_ann,
        trend_strength=trend,
        return_persistence=persistence,
        return_60bar=ret_60,
        confidence=confidence,
    )


def _bars_per_year_from_index(idx: pd.Index) -> float:
    if len(idx) < 2:
        return 252.0
    deltas = pd.Series(idx).diff().dropna()
    if deltas.empty:
        return 252.0
    seconds = deltas.dt.total_seconds().median()
    if seconds <= 0:
        return 252.0
    return (365 * 24 * 3600) / seconds


def _atr(df: pd.DataFrame, period: int = 14) -> float:
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    atr = tr.rolling(period, min_periods=period).mean().iloc[-1]
    return float(atr) if not pd.isna(atr) else float(tr.mean())
