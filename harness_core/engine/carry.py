"""Delta-neutral carry backtest — World 2 (grammar tier T2, two-leg execution).

The flagship carry trade: hold **long spot + short perp** of the same asset. The
two legs' price moves cancel (delta-neutral), so the book just **collects the
funding** the short perp earns when funding is positive. Single-instrument
Nautilus can't hold two simultaneous legs, so — like the cross-sectional engine —
this is a dedicated vectorized two-leg engine, routed from run_backtest when the
graph has a `delta-neutral-carry` node.

Reuses _compute_metrics + _validation_gate so Sharpe/gate are identical to every
other lesson. Deterministic. Funding is collected on the short leg each interval
the book is held; the book is held only when funding is favourable (no point
paying funding to be delta-neutral).
"""
from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

from harness_core.data_service.ccxt_funding import get_funding_series
from harness_core.engine.data_loader import load_ohlcv, parse_iso

logger = logging.getLogger(__name__)

COST_PER_TURNOVER = 0.0006  # taker fee + slippage, one side, per unit of leg turnover


def _spot_symbol(perp: str) -> str:
    # "BTC/USDT:USDT" (perp) -> "BTC/USDT" (spot)
    return perp.split(":")[0]


def run_carry_backtest(
    compiled: Any,
    *,
    start_date: str,
    end_date: str,
    initial_capital: float = 10_000.0,
    **_ignored: Any,
):
    from harness_core.engine.backtest import BacktestResult, _compute_metrics, _validation_gate

    p = (compiled.carry or {}).get("params", {})
    asset = p.get("asset", "BTC/USDT:USDT")
    exchange = p.get("exchange", "binance")
    tf = p.get("timeframe", "8h")
    # only hold the book when funding (per interval) is above this — default 0,
    # i.e. hold whenever shorts are paid. In bps of the per-interval rate.
    entry_funding_bps = float(p.get("entry_funding_bps", 0.0))
    gross = float(p.get("gross_exposure", 1.0))

    start_dt, end_dt = parse_iso(start_date), parse_iso(end_date)
    spot_sym = _spot_symbol(asset)

    try:
        perp_df, src = load_ohlcv(asset, tf, start_dt, end_dt, exchange=exchange)
        spot_df, _ = load_ohlcv(spot_sym, tf, start_dt, end_dt, exchange=exchange)
    except Exception as e:  # noqa: BLE001
        return BacktestResult(status="error", error=f"carry data load failed: {e}", error_code="NO_DATA")
    if perp_df is None or spot_df is None or not len(perp_df) or not len(spot_df):
        return BacktestResult(status="error", error="missing spot or perp data", error_code="NO_DATA")
    funding = get_funding_series(asset, exchange, start_dt, end_dt)
    if funding is None or funding.empty:
        return BacktestResult(status="error", error="no funding history", error_code="NO_DATA")

    # align all three on the perp bar clock
    idx = perp_df.index
    perp = perp_df["close"].astype(float)
    spot = spot_df["close"].reindex(idx).ffill().astype(float)
    fund = funding.reindex(idx.union(funding.index)).sort_index().ffill().reindex(idx).fillna(0.0)

    df = pd.DataFrame({"perp": perp, "spot": spot, "fund": fund}).dropna()
    if len(df) < 30:
        return BacktestResult(status="error", error="window too short", error_code="WINDOW_TOO_SHORT")

    spot_ret = df["spot"].pct_change().fillna(0.0)
    perp_ret = df["perp"].pct_change().fillna(0.0)
    thresh = entry_funding_bps / 10_000.0

    # decide holding from PRIOR-bar funding (no look-ahead): hold the delta-neutral
    # book this bar if last funding print was favourable.
    hold = (df["fund"].shift(1) > thresh).astype(float)

    w_spot = hold * (gross / 2.0)
    w_perp = -hold * (gross / 2.0)
    # price P&L: the two legs cancel by construction (delta-neutral); residual is
    # basis drift between spot and perp.
    price_pnl = w_spot.shift(1).fillna(0.0) * spot_ret + w_perp.shift(1).fillna(0.0) * perp_ret
    # funding income: the SHORT perp earns funding each interval it's held —
    # signed, so it collects when funding is positive and pays if it ever turns
    # negative while still held (w_perp.shift(1) is 0 on unheld bars).
    funding_income = w_perp.shift(1).fillna(0.0).abs() * df["fund"]
    # turnover when the book opens/closes (both legs move)
    turnover = (w_spot - w_spot.shift(1)).abs() + (w_perp - w_perp.shift(1)).abs()
    cost = turnover * COST_PER_TURNOVER
    book_ret = (price_pnl + funding_income - cost).fillna(0.0)

    equity_vals = (1.0 + book_ret).cumprod() * initial_capital
    equity_curve: list[dict[str, Any]] = []
    peak = initial_capital
    for ts, eq in equity_vals.items():
        peak = max(peak, float(eq))
        dd = (peak - float(eq)) / peak * 100 if peak > 0 else 0.0
        equity_curve.append({"timestamp": ts.isoformat(), "equity": round(float(eq), 2), "drawdown_pct": round(dd, 3)})
    final_equity = float(equity_vals.iloc[-1])

    # trades = contiguous holding episodes
    trades: list[dict[str, Any]] = []
    held = hold.values
    ts_idx = df.index
    k = 0
    nbar = len(df)
    while k < nbar:
        if held[k] > 0:
            j = k
            while j + 1 < nbar and held[j + 1] > 0:
                j += 1
            seg = book_ret.iloc[k:j + 1].sum()
            trades.append({
                "asset": f"{spot_sym}+short-perp",
                "direction": "carry",
                "entry_price": round(float(df["perp"].iloc[k]), 4),
                "exit_price": round(float(df["perp"].iloc[j]), 4),
                "quantity": round(initial_capital / float(df["perp"].iloc[k]), 8),
                "pnl": round(float(seg) * initial_capital, 4),
                "pnl_pct": round(float(seg) * 100, 4),
                "entry_time": ts_idx[k].isoformat(),
                "exit_time": ts_idx[j].isoformat(),
            })
            k = j + 1
        else:
            k += 1

    metrics = _compute_metrics(initial_capital, final_equity, equity_curve, trades)
    metrics["data_source"] = src
    metrics["timeframe"] = tf
    metrics["total_slippage_cost_usd"] = round(float(cost.sum()) * initial_capital, 2)
    metrics["total_funding_cost_usd"] = -round(float(funding_income.sum()) * initial_capital, 2)  # negative cost = income
    metrics["bars_in_book_pct"] = round(float(hold.mean()) * 100, 1)
    # benchmark = buy-and-hold spot
    bench = (1.0 + spot_ret).cumprod()
    metrics["benchmark_return_pct"] = round((float(bench.iloc[-1]) - 1.0) * 100, 3)
    metrics["alpha_pct"] = round(metrics["total_return_pct"] - metrics["benchmark_return_pct"], 3)

    validation = _validation_gate(trades, metrics)
    return BacktestResult(
        status="ok", metrics=metrics, equity_curve=equity_curve, trades=trades,
        validation_gate=validation,
        benchmark_curve=[{"timestamp": ts.isoformat(), "value": round(float(v), 4)} for ts, v in bench.items()],
    )
