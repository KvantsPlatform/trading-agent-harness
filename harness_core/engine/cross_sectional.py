"""Cross-sectional long-short backtest — World 4 (grammar tier T3).

Single-instrument Nautilus can't express a ranked, rebalanced *basket*, so this
is a dedicated vectorized portfolio engine (the standard way cross-sectional is
backtested) — routed from run_backtest when the graph has a `universe` node, the
same split as the stock path. Each rebalance it ranks the universe by a
trailing-return factor, longs the top-N and (if market-neutral) shorts the
bottom-N dollar-neutral, holds to the next rebalance, and charges turnover cost.

It reuses `_compute_metrics` + `_validation_gate` from the main engine, so Sharpe,
drawdown and the gate are computed identically to every other lesson. Pure pandas
and fully deterministic (ties broken by the universe's listed order).
"""
from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

from harness_core.engine.data_loader import load_ohlcv, parse_iso

logger = logging.getLogger(__name__)

# Round-trip-ish cost charged per unit of weight turnover at each rebalance
# (taker fee + slippage, one side). A full 2x-gross rebalance that rotates every
# name has turnover ~2, so ~12 bps of drag — realistic for a liquid-alt book.
COST_PER_TURNOVER = 0.0006


def run_cross_sectional_backtest(
    compiled: Any,
    *,
    start_date: str,
    end_date: str,
    initial_capital: float = 10_000.0,
    **_ignored: Any,
):
    from harness_core.engine.backtest import BacktestResult, _compute_metrics, _validation_gate

    spec = compiled.cross_sectional or {}
    uni = spec.get("universe", {})
    p = spec.get("params", {})
    assets: list[str] = list(uni.get("assets", []))
    tf: str = uni.get("timeframe", "1d")
    exchange: str = uni.get("exchange", "binance")
    lookback = int(p.get("lookback", 30))
    top_n = int(p.get("top_n", 3))
    bottom_n = int(p.get("bottom_n", 3))
    rebal = int(p.get("rebalance_bars", 7))
    market_neutral = bool(p.get("market_neutral", True))
    # Gross exposure of the book (sum of |weights|). 1.0 = a fully-invested $1
    # book; for a market-neutral LS that's 0.5 long + 0.5 short. Keeping gross at
    # 1 (not 2) roughly halves the momentum-crash drawdown — the knob that keeps
    # the book inside the crisis-stress gate.
    gross = float(p.get("gross_exposure", 1.0))

    if len(assets) < top_n + bottom_n:
        return BacktestResult(status="error", error="universe smaller than top_n+bottom_n", error_code="UNIVERSE_TOO_SMALL")

    start_dt, end_dt = parse_iso(start_date), parse_iso(end_date)

    # T3b — dynamic point-in-time universe: if >0, at each rebalance only the
    # top-K assets by TRAILING dollar-volume (computed from data up to that bar,
    # so it's survivorship-free / no look-ahead) are eligible to be ranked.
    # Membership rotates as liquidity shifts and as names list/delist. 0 = static
    # universe (T3a).
    liquidity_top_k = int(p.get("liquidity_top_k", 0))

    # ---- load close + volume panels for the universe ----
    closes: dict[str, pd.Series] = {}
    vols: dict[str, pd.Series] = {}
    data_source = "unknown"
    for a in assets:
        try:
            df, src = load_ohlcv(a, tf, start_dt, end_dt, exchange=exchange)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"cross-sectional: load failed {a}: {e}")
            continue
        if df is not None and len(df):
            closes[a] = df["close"].astype(float)
            vols[a] = (df["close"].astype(float) * df["volume"].astype(float))  # dollar volume
            data_source = src
    if len(closes) < top_n + bottom_n:
        return BacktestResult(status="error", error="not enough universe assets had data", error_code="NO_DATA")

    # which factor(s) to rank on: "momentum" (trailing return, higher=better),
    # "low_vol" (lower realised vol = better), "multi" (composite of both,
    # cross-sectionally z-scored each rebalance — a simple multi-factor model),
    # or "funding" (rank by trailing perp funding — the carry cross-section).
    factor_kind = str(p.get("factor", "momentum"))

    panel = pd.DataFrame(closes).sort_index()
    panel = panel[~panel.index.duplicated(keep="last")]
    rets = panel.pct_change()
    momentum = panel.pct_change(lookback)            # higher = stronger trailing return
    inv_vol = -rets.rolling(lookback).std()          # higher (less negative) = lower vol
    # trailing dollar-volume (PIT liquidity), aligned to the close panel
    dvol = pd.DataFrame(vols).reindex(panel.index).rolling(lookback, min_periods=1).mean()

    # ---- funding factor: the carry cross-section ----
    # Perp funding is the carry signal (and, here, the actual return source). We
    # rank by trailing-mean funding and HARVEST it: a short position in a high-
    # funding name COLLECTS funding each period, a long PAYS it. So the book longs
    # the cheapest-funded names and shorts the richest, harvesting the funding
    # *spread* dollar-neutral — and the funding cashflow is added to the P&L below,
    # because that cashflow IS the edge (not just a price predictor).
    trailing_funding = None  # daily-mean funding, trailing-averaged, aligned to panel
    funding_daily = None     # per-bar daily funding (for the P&L cashflow)
    if factor_kind in ("funding", "carry_momentum"):
        from harness_core.data_service.ccxt_funding import get_funding_series

        fcols: dict[str, pd.Series] = {}
        for a in list(panel.columns):
            try:
                fs = get_funding_series(a, exchange, start_dt, end_dt)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"funding factor: load failed {a}: {e}")
                fs = None
            if fs is not None and len(fs):
                # 8h funding → daily total (3 intervals/day); align to the close panel
                fcols[a] = fs.resample("1D").sum()
        if len(fcols) >= top_n + bottom_n:
            fpanel = pd.DataFrame(fcols)
            # Align the funding index to the close panel's tz so reindex matches
            # (the OHLCV panel is tz-aware UTC; funding is too — don't strip it).
            if panel.index.tz is None and fpanel.index.tz is not None:
                fpanel.index = fpanel.index.tz_localize(None)
            elif panel.index.tz is not None and fpanel.index.tz is None:
                fpanel.index = fpanel.index.tz_localize("UTC")
            funding_daily = fpanel.reindex(panel.index).fillna(0.0)
            trailing_funding = funding_daily.rolling(lookback, min_periods=max(2, lookback // 2)).mean()

    def _z(s: pd.Series) -> pd.Series:
        s = s.dropna()
        sd = s.std()
        return (s - s.mean()) / sd if sd and sd > 0 else s * 0.0

    def _score(i: int, eligible: list[str]) -> pd.Series:
        """Higher score = more attractive (goes long). Computed over `eligible`."""
        if factor_kind == "low_vol":
            return inv_vol.iloc[i].reindex(eligible).dropna()
        if factor_kind == "reversal":
            # short-term reversal: long recent LOSERS, short recent winners
            return (-momentum.iloc[i]).reindex(eligible).dropna()
        if factor_kind == "funding":
            # carry cross-section: LOW funding = long (cheap to hold / paid to hold),
            # HIGH funding = short (collect the crowded-long funding). Higher score → long.
            return (-trailing_funding.iloc[i]).reindex(eligible).dropna()
        if factor_kind in ("multi", "combo"):
            zc = _z(momentum.iloc[i].reindex(eligible)).add(
                _z(inv_vol.iloc[i].reindex(eligible)), fill_value=0.0)
            return zc.dropna()
        if factor_kind == "carry_momentum":
            # two-factor neutral book: z-scored momentum + z-scored carry (low
            # funding = good), summed. Classic complementary pair — momentum rides
            # trends, carry leans against crowded funding; they tend to pay at
            # different times. Funding cashflow is harvested in the P&L below.
            zc = _z(momentum.iloc[i].reindex(eligible)).add(
                _z((-trailing_funding.iloc[i]).reindex(eligible)), fill_value=0.0)
            return zc.dropna()
        return momentum.iloc[i].reindex(eligible).dropna()  # momentum (default)

    n = len(panel)
    if n <= lookback + rebal:
        return BacktestResult(status="error", error="window too short for lookback+rebalance", error_code="WINDOW_TOO_SHORT")

    cols = list(panel.columns)
    wmat = pd.DataFrame(0.0, index=panel.index, columns=cols)
    rebal_rows: list[int] = []
    for i in range(lookback, n, rebal):
        # eligible = names with the data each factor needs
        if factor_kind == "funding":
            valid = trailing_funding.iloc[i].dropna().index
        elif factor_kind == "carry_momentum":
            valid = momentum.iloc[i].dropna().index.intersection(trailing_funding.iloc[i].dropna().index)
        else:
            valid = momentum.iloc[i].dropna().index.intersection(inv_vol.iloc[i].dropna().index)
        eligible = list(valid)
        if liquidity_top_k and len(eligible) > liquidity_top_k:
            liq = dvol.iloc[i].reindex(eligible).dropna()
            eligible = list(liq.sort_values(ascending=False, kind="mergesort").index[:liquidity_top_k])
        f = _score(i, eligible)
        if len(f) < top_n + bottom_n:
            continue
        ranked = f.sort_values(ascending=False, kind="mergesort")  # stable → deterministic ties
        longs = list(ranked.index[:top_n])
        shorts = list(ranked.index[-bottom_n:]) if market_neutral else []
        w = pd.Series(0.0, index=cols)
        if shorts:
            # market-neutral: split gross half long, half short
            w[longs] = (gross / 2.0) / top_n
            w[shorts] = -(gross / 2.0) / bottom_n
        else:
            # long-only: full gross across the longs
            w[longs] = gross / top_n
        wmat.iloc[i] = w.values
        rebal_rows.append(i)

    if not rebal_rows:
        return BacktestResult(status="error", error="no valid rebalance dates", error_code="NO_TRADES")

    # weights apply from each rebalance bar until the next (forward fill the set rows)
    wmat = wmat.where(wmat.ne(0).any(axis=1).cumsum().gt(0))  # keep pre-first-rebalance as NaN→0
    # build held weights: set only on rebalance rows, ffill between
    held = pd.DataFrame(np.nan, index=panel.index, columns=cols)
    for i in rebal_rows:
        held.iloc[i] = wmat.iloc[i].values
    held = held.ffill().fillna(0.0)

    # portfolio return uses YESTERDAY's weights applied to TODAY's return
    port_ret = (held.shift(1) * rets).sum(axis=1)
    turnover = (held - held.shift(1)).abs().sum(axis=1)
    port_ret = port_ret - turnover * COST_PER_TURNOVER
    # funding cashflow (carry cross-section only): holding a name accrues funding —
    # a short COLLECTS positive funding, a long PAYS it. funding_pnl = -(w * funding).
    # This is the edge for the funding factor, so it must be in the return, not a cost.
    funding_income = None
    if funding_daily is not None:
        funding_income = -(held.shift(1) * funding_daily).sum(axis=1)
        port_ret = port_ret + funding_income
    port_ret = port_ret.fillna(0.0)

    equity_vals = (1.0 + port_ret).cumprod() * initial_capital
    # equity curve with drawdown
    equity_curve: list[dict[str, Any]] = []
    peak = initial_capital
    for ts, eq in equity_vals.items():
        peak = max(peak, float(eq))
        dd = (peak - float(eq)) / peak * 100 if peak > 0 else 0.0
        equity_curve.append({"timestamp": ts.isoformat(), "equity": round(float(eq), 2), "drawdown_pct": round(dd, 3)})
    final_equity = float(equity_vals.iloc[-1])

    # ---- trades: one leg per name held over each rebalance period ----
    trades: list[dict[str, Any]] = []
    for k, i in enumerate(rebal_rows):
        j = rebal_rows[k + 1] if k + 1 < len(rebal_rows) else n - 1
        ts_in = panel.index[i]
        w_row = wmat.iloc[i]
        for asset in cols:
            weight = float(w_row[asset])
            if weight == 0:
                continue
            p0 = float(panel[asset].iloc[i])
            p1 = float(panel[asset].iloc[j])
            if not np.isfinite(p0) or not np.isfinite(p1) or p0 <= 0:
                continue
            leg_ret = weight * (p1 / p0 - 1.0)  # weight carries the long/short sign
            # funding accrued over the holding period (short collects, long pays)
            if funding_daily is not None and asset in funding_daily.columns:
                leg_ret += -weight * float(funding_daily[asset].iloc[i + 1 : j + 1].sum())
            pnl = leg_ret * initial_capital - abs(weight) * COST_PER_TURNOVER * initial_capital
            trades.append({
                "asset": asset,
                "direction": "long" if weight > 0 else "short",
                "entry_price": round(p0, 6),
                "exit_price": round(p1, 6),
                "quantity": round(abs(weight) * initial_capital / p0, 8),
                "pnl": round(pnl, 4),
                "pnl_pct": round(leg_ret * 100, 4),
                "entry_time": ts_in.isoformat(),
                "exit_time": panel.index[j].isoformat(),
            })

    metrics = _compute_metrics(initial_capital, final_equity, equity_curve, trades)
    metrics["data_source"] = data_source
    metrics["timeframe"] = tf
    metrics["universe_size"] = len(cols)
    metrics["rebalances"] = len(rebal_rows)
    # funding harvested over the run (negative cost = income earned by the book)
    metrics["total_funding_cost_usd"] = (
        round(-float(funding_income.fillna(0.0).sum()) * initial_capital, 2)
        if funding_income is not None else 0.0
    )
    metrics["total_slippage_cost_usd"] = round(
        float((turnover * COST_PER_TURNOVER).sum()) * initial_capital, 2
    )
    # benchmark = equal-weight buy-and-hold of the universe
    bench_ret = rets.mean(axis=1).fillna(0.0)
    bench_eq = (1.0 + bench_ret).cumprod()
    metrics["benchmark_return_pct"] = round((float(bench_eq.iloc[-1]) - 1.0) * 100, 3)
    metrics["alpha_pct"] = round(metrics["total_return_pct"] - metrics["benchmark_return_pct"], 3)

    validation = _validation_gate(trades, metrics)

    return BacktestResult(
        status="ok",
        metrics=metrics,
        equity_curve=equity_curve,
        trades=trades,
        validation_gate=validation,
        benchmark_curve=[{"timestamp": ts.isoformat(), "value": round(float(v), 4)} for ts, v in bench_eq.items()],
    )
