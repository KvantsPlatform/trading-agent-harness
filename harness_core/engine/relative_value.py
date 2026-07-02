"""Relative-value pairs trade — World 3 (two-leg statistical arbitrage).

Long one asset / short a related one when their price *spread* diverges from its
norm, betting the spread mean-reverts. Like carry + cross-sectional, this is a
two-leg book the single-instrument engine can't express, so it's a dedicated
vectorized engine routed when the graph has a `pairs-trade` node.

Spread = log(A / B); z = (spread − rolling mean) / rolling std over `lookback`.
When z ≥ entry_z the spread is stretched high → SHORT it (short A, long B); when
z ≤ −entry_z → LONG it (long A, short B); flatten when |z| ≤ exit_z. Reuses
_compute_metrics + _validation_gate. Deterministic (explicit position walk).
"""
from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

from harness_core.engine.data_loader import load_ohlcv, parse_iso

logger = logging.getLogger(__name__)

COST_PER_TURNOVER = 0.0006


def run_pairs_backtest(
    compiled: Any,
    *,
    start_date: str,
    end_date: str,
    initial_capital: float = 10_000.0,
    **_ignored: Any,
):
    from harness_core.engine.backtest import BacktestResult, _compute_metrics, _validation_gate

    p = (compiled.pairs or {}).get("params", {})
    asset_a = p.get("asset_a", "ETH/USDT:USDT")
    asset_b = p.get("asset_b", "BTC/USDT:USDT")
    exchange = p.get("exchange", "binance")
    tf = p.get("timeframe", "1d")
    lookback = int(p.get("lookback", 30))
    entry_z = float(p.get("entry_z", 2.0))
    exit_z = float(p.get("exit_z", 0.5))
    gross = float(p.get("gross_exposure", 1.0))

    start_dt, end_dt = parse_iso(start_date), parse_iso(end_date)
    try:
        da, src = load_ohlcv(asset_a, tf, start_dt, end_dt, exchange=exchange)
        db, _ = load_ohlcv(asset_b, tf, start_dt, end_dt, exchange=exchange)
    except Exception as e:  # noqa: BLE001
        return BacktestResult(status="error", error=f"pairs data load failed: {e}", error_code="NO_DATA")
    if da is None or db is None or not len(da) or not len(db):
        return BacktestResult(status="error", error="missing data for one leg", error_code="NO_DATA")

    df = pd.DataFrame({"a": da["close"].astype(float), "b": db["close"].astype(float)}).dropna()
    if len(df) < lookback + 10:
        return BacktestResult(status="error", error="window too short for lookback", error_code="WINDOW_TOO_SHORT")

    a_ret = df["a"].pct_change().fillna(0.0)
    b_ret = df["b"].pct_change().fillna(0.0)
    spread = np.log(df["a"] / df["b"])
    z = (spread - spread.rolling(lookback).mean()) / spread.rolling(lookback).std()
    zv = z.values

    # explicit, deterministic position walk on the PRIOR bar's z (no look-ahead)
    n = len(df)
    pos = np.zeros(n)  # +1 long spread (long A/short B), -1 short spread
    cur = 0
    for i in range(1, n):
        zi = zv[i - 1]
        if not np.isfinite(zi):
            pos[i] = 0; cur = 0; continue
        if cur == 0:
            if zi >= entry_z:
                cur = -1
            elif zi <= -entry_z:
                cur = 1
        else:
            if abs(zi) <= exit_z:
                cur = 0
        pos[i] = cur

    pos = pd.Series(pos, index=df.index)
    w_a = pos * (gross / 2.0)
    w_b = -pos * (gross / 2.0)
    book_ret = (w_a.shift(1).fillna(0.0) * a_ret + w_b.shift(1).fillna(0.0) * b_ret)
    turnover = (w_a - w_a.shift(1)).abs() + (w_b - w_b.shift(1)).abs()
    book_ret = (book_ret - turnover * COST_PER_TURNOVER).fillna(0.0)

    equity_vals = (1.0 + book_ret).cumprod() * initial_capital
    equity_curve: list[dict[str, Any]] = []
    peak = initial_capital
    for ts, eq in equity_vals.items():
        peak = max(peak, float(eq))
        dd = (peak - float(eq)) / peak * 100 if peak > 0 else 0.0
        equity_curve.append({"timestamp": ts.isoformat(), "equity": round(float(eq), 2), "drawdown_pct": round(dd, 3)})
    final_equity = float(equity_vals.iloc[-1])

    # trades = contiguous position episodes
    trades: list[dict[str, Any]] = []
    pv = pos.values
    k = 0
    while k < n:
        if pv[k] != 0:
            j = k
            while j + 1 < n and pv[j + 1] == pv[k]:
                j += 1
            seg = book_ret.iloc[k:j + 1].sum()
            trades.append({
                "asset": f"{asset_a.split('/')[0]}/{asset_b.split('/')[0]}",
                "direction": "long-spread" if pv[k] > 0 else "short-spread",
                "entry_price": round(float(spread.iloc[k]), 6),
                "exit_price": round(float(spread.iloc[j]), 6),
                "quantity": round(initial_capital / float(df["a"].iloc[k]), 8),
                "pnl": round(float(seg) * initial_capital, 4),
                "pnl_pct": round(float(seg) * 100, 4),
                "entry_time": df.index[k].isoformat(),
                "exit_time": df.index[j].isoformat(),
            })
            k = j + 1
        else:
            k += 1

    metrics = _compute_metrics(initial_capital, final_equity, equity_curve, trades)
    metrics["data_source"] = src
    metrics["timeframe"] = tf
    metrics["total_funding_cost_usd"] = 0.0
    metrics["total_slippage_cost_usd"] = round(float((turnover * COST_PER_TURNOVER).sum()) * initial_capital, 2)
    metrics["bars_in_book_pct"] = round(float((pos != 0).mean()) * 100, 1)
    # benchmark = buy-and-hold leg A
    bench = (1.0 + a_ret).cumprod()
    metrics["benchmark_return_pct"] = round((float(bench.iloc[-1]) - 1.0) * 100, 3)
    metrics["alpha_pct"] = round(metrics["total_return_pct"] - metrics["benchmark_return_pct"], 3)

    validation = _validation_gate(trades, metrics)
    return BacktestResult(
        status="ok", metrics=metrics, equity_curve=equity_curve, trades=trades,
        validation_gate=validation,
        benchmark_curve=[{"timestamp": ts.isoformat(), "value": round(float(v), 4)} for ts, v in bench.items()],
    )
