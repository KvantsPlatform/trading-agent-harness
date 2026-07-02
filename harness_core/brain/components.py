from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd


MIN_TRADES_FOR_STATS = 5
MIN_TRADES_FOR_HIGH_CONFIDENCE = 30
EVOLUTION_DIMS = [
    "sizing_quality",
    "regime_adaptation",
    "drawdown_management",
    "execution_efficiency",
    "correlation_awareness",
    "learning_velocity",
]


def _safe(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except (TypeError, ValueError):
        return default


def _ci_low(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    arr = np.array(values)
    mean = arr.mean()
    se = arr.std(ddof=1) / math.sqrt(len(arr))
    return float(mean - 1.96 * se)


def _insufficient_component(
    n_trades: int,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "available": False,
        "n_trades": int(n_trades),
        "reason": reason or f"need >={MIN_TRADES_FOR_STATS} trades",
    }


def _evidence_summary(trades: pd.DataFrame) -> dict[str, Any]:
    total_trades = int(len(trades))
    if total_trades == 0 or "mode" not in trades.columns:
        return {"total_trades": total_trades, "mode_counts": {}}

    mode_counts: dict[str, int] = {}
    mode_order = ("backtest", "live")
    mode_values = trades["mode"].astype("string").fillna("unknown")

    for mode in mode_order:
        count = int((mode_values == mode).sum())
        if count:
            mode_counts[mode] = count

    remaining = mode_values[~mode_values.isin(mode_order)].value_counts()
    for mode, count in remaining.items():
        mode_name = str(mode or "unknown")
        if not mode_name or mode_name == "<NA>":
            mode_name = "unknown"
        mode_counts[mode_name] = int(count)

    return {
        "total_trades": total_trades,
        "mode_counts": mode_counts,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Component 1: Personal Factor Model
# ─────────────────────────────────────────────────────────────────────────────

def compute_factor_model(trades: pd.DataFrame) -> dict[str, Any]:
    """OLS regression of trade returns on factor exposures captured at entry.

    Decomposes pnl_pct into BTC-beta + momentum-beta + meanrev-beta + idiosyncratic alpha.
    Each trade row already carries `factor_btc_beta`, `factor_momentum_beta`, `factor_meanrev_beta`
    set at entry — we use those as features and `pnl_pct` as the target.
    """
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    features = trades[["factor_btc_beta", "factor_momentum_beta", "factor_meanrev_beta"]].astype(float)
    target = trades["pnl_pct"].astype(float)

    valid = features.notna().all(axis=1) & target.notna()
    features = features[valid].values
    target_arr = target[valid].values
    if len(target_arr) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(target_arr), reason="insufficient valid rows")

    X = np.column_stack([np.ones(len(features)), features])
    try:
        beta, *_ = np.linalg.lstsq(X, target_arr, rcond=None)
    except np.linalg.LinAlgError:
        return _insufficient_component(len(target_arr), reason="linalg error")

    residuals = target_arr - X @ beta
    sse = float(np.sum(residuals ** 2))
    sst = float(np.sum((target_arr - target_arr.mean()) ** 2))
    r_squared = float(1 - sse / sst) if sst > 1e-12 else 0.0

    intercept, btc, mom, mr = [float(b) for b in beta]
    explained_var = max(sst - sse, 0.0)
    decomposition = _decompose_variance(features, beta[1:])

    return {
        "available": True,
        "n_trades": int(len(target_arr)),
        "alpha_per_trade_pct": round(intercept, 4),
        "alpha_annualised_pct": round(intercept * 252, 3),
        "r_squared": round(r_squared, 3),
        "betas": {
            "btc": round(btc, 3),
            "momentum": round(mom, 3),
            "meanrev": round(mr, 3),
        },
        "variance_decomposition": decomposition,
    }


def _decompose_variance(features: np.ndarray, betas: np.ndarray) -> dict[str, float]:
    if features.size == 0:
        return {"btc": 0, "momentum": 0, "meanrev": 0, "idiosyncratic": 1.0}
    var_total = float(np.var(features @ betas)) if features.shape[0] > 1 else 0.0
    contribs: dict[str, float] = {}
    names = ["btc", "momentum", "meanrev"]
    for i, name in enumerate(names):
        col = features[:, i] * betas[i]
        contribs[name] = float(np.var(col)) if features.shape[0] > 1 else 0.0
    explained = sum(contribs.values())
    out: dict[str, float] = {}
    if explained > 1e-12:
        for k, v in contribs.items():
            out[k] = round(v / (explained + 1e-9), 3)
    out["idiosyncratic"] = round(1.0 - sum(out.values()), 3)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Component 2: Behavioural Signature
# ─────────────────────────────────────────────────────────────────────────────

def compute_behavioural_signature(trades: pd.DataFrame) -> dict[str, Any]:
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    df = trades.copy()
    notional_pct = (df["entry_price"] * df["quantity"]) / df["equity_at_entry"].replace(0, np.nan)

    sizing_by_vol = (
        df.assign(vol_bucket=pd.cut(df["vol_at_entry"].fillna(0), bins=[-0.001, 0.3, 0.6, 1.0, 5.0],
                                      labels=["low", "mid", "high", "extreme"]))
        .groupby("vol_bucket", observed=True)
        .apply(lambda g: float(np.nanmedian((g["entry_price"] * g["quantity"]) / g["equity_at_entry"].replace(0, np.nan))) if len(g) > 0 else 0.0)
        .to_dict()
    )

    win_streak, loss_streak = _streak_distribution(df)

    bars_held = df["bars_held"].astype(float).fillna(0)
    cadence_median = float(np.nanmedian(bars_held)) if len(bars_held) else 0.0
    cadence_iqr = float(np.nanpercentile(bars_held, 75) - np.nanpercentile(bars_held, 25)) if len(bars_held) > 4 else 0.0

    drawdown_response = _drawdown_response(df)
    holding_persistence = _holding_persistence(df)

    return {
        "available": True,
        "n_trades": int(len(df)),
        "median_size_pct_equity": round(float(np.nanmedian(notional_pct)) * 100, 3) if len(notional_pct) else 0,
        "sizing_by_vol": {str(k): round(_safe(v), 4) for k, v in sizing_by_vol.items()},
        "drawdown_response": drawdown_response,
        "win_streak_distribution": win_streak,
        "loss_streak_distribution": loss_streak,
        "cadence_bars": {"median": cadence_median, "iqr": cadence_iqr},
        "holding_persistence": holding_persistence,
    }


def _streak_distribution(df: pd.DataFrame) -> tuple[dict[str, int], dict[str, int]]:
    wins = df["pnl_usd"] > 0
    win_streaks: list[int] = []
    loss_streaks: list[int] = []
    cur_w = cur_l = 0
    for w in wins:
        if w:
            cur_w += 1
            if cur_l > 0:
                loss_streaks.append(cur_l)
                cur_l = 0
        else:
            cur_l += 1
            if cur_w > 0:
                win_streaks.append(cur_w)
                cur_w = 0
    if cur_w:
        win_streaks.append(cur_w)
    if cur_l:
        loss_streaks.append(cur_l)
    out_w = {"max": int(max(win_streaks, default=0)), "median": int(np.median(win_streaks)) if win_streaks else 0, "count": len(win_streaks)}
    out_l = {"max": int(max(loss_streaks, default=0)), "median": int(np.median(loss_streaks)) if loss_streaks else 0, "count": len(loss_streaks)}
    return out_w, out_l


def _drawdown_response(df: pd.DataFrame) -> dict[str, float]:
    if "drawdown_at_entry" not in df.columns or len(df) < MIN_TRADES_FOR_STATS:
        return {"slope_size_vs_drawdown": 0.0, "available": False}
    notional_pct = (df["entry_price"] * df["quantity"]) / df["equity_at_entry"].replace(0, np.nan)
    dd = df["drawdown_at_entry"].astype(float).fillna(0)
    valid = notional_pct.notna() & dd.notna()
    x = dd[valid].values
    y = notional_pct[valid].values
    if len(x) < 4 or x.std() < 1e-9:
        return {"slope_size_vs_drawdown": 0.0, "available": False}
    slope = float(np.polyfit(x, y, 1)[0])
    return {
        "slope_size_vs_drawdown": round(slope, 5),
        "interpretation": "reduces" if slope < -0.001 else ("escalates" if slope > 0.001 else "stable"),
        "available": True,
    }


def _holding_persistence(df: pd.DataFrame) -> dict[str, Any]:
    if len(df) < MIN_TRADES_FOR_STATS:
        return {"available": False}
    bars = df["bars_held"].astype(float).fillna(0).values
    if len(bars) < 4:
        return {"available": False}
    if bars.std() < 1e-9:
        return {"autocorr": 0.0, "available": True}
    ac = float(np.corrcoef(bars[:-1], bars[1:])[0, 1])
    if math.isnan(ac):
        ac = 0.0
    return {"autocorr": round(ac, 3), "available": True}


# ─────────────────────────────────────────────────────────────────────────────
# Component 3: Regime Map
# ─────────────────────────────────────────────────────────────────────────────

def compute_regime_map(trades: pd.DataFrame) -> dict[str, Any]:
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    df = trades.copy()
    df["regime_at_entry"] = df["regime_at_entry"].astype(str).fillna("unknown")
    cells: dict[str, dict[str, Any]] = {}
    for regime, g in df.groupby("regime_at_entry"):
        if len(g) == 0:
            continue
        wins = g["pnl_usd"] > 0
        ret_arr = g["pnl_pct"].astype(float).values
        sharpe = float(np.mean(ret_arr) / np.std(ret_arr) * math.sqrt(252)) if np.std(ret_arr) > 1e-9 else 0.0
        cells[regime] = {
            "trade_count": int(len(g)),
            "win_rate": round(float(wins.mean()) * 100, 2),
            "avg_return_pct": round(float(np.mean(ret_arr)), 4),
            "median_return_pct": round(float(np.median(ret_arr)), 4),
            "sharpe": round(sharpe, 3),
            "max_drawdown_pct": round(float(np.min(g["mae_pct"].astype(float))) if len(g) else 0, 3),
            "avg_holding_bars": float(np.mean(g["bars_held"].astype(float))),
            "ci_low_return_pct": round(_ci_low(ret_arr.tolist()), 4),
            "confidence": "high" if len(g) >= MIN_TRADES_FOR_HIGH_CONFIDENCE else "low",
        }

    return {
        "available": True,
        "n_trades": int(len(df)),
        "regimes_observed": len(cells),
        "cells": cells,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Component 4: Sizing Calibration
# ─────────────────────────────────────────────────────────────────────────────

def compute_sizing_calibration(trades: pd.DataFrame) -> dict[str, Any]:
    """For each trade compute the difference between actual size and what would have been
    optimal in hindsight (size proportional to sign(pnl) * confidence). Aggregate by regime + conviction.
    """
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    df = trades.copy()
    notional = (df["entry_price"] * df["quantity"])
    notional_pct = notional / df["equity_at_entry"].replace(0, np.nan)
    df["actual_size_pct"] = notional_pct

    optimal_sign = np.sign(df["pnl_pct"].astype(float))
    df["optimal_size_pct"] = optimal_sign.abs() * df["actual_size_pct"]

    df["size_efficiency"] = np.where(
        optimal_sign > 0,
        1.0,
        np.where(optimal_sign < 0, 0.5, 1.0),
    )

    df["regime_at_entry"] = df["regime_at_entry"].astype(str).fillna("unknown")
    by_regime: dict[str, dict[str, Any]] = {}
    for regime, g in df.groupby("regime_at_entry"):
        if len(g) < 3:
            continue
        win_rate = float((g["pnl_usd"] > 0).mean())
        med_size = float(np.nanmedian(g["actual_size_pct"]))
        median_winner_size = float(np.nanmedian(g.loc[g["pnl_usd"] > 0, "actual_size_pct"])) if (g["pnl_usd"] > 0).any() else med_size
        median_loser_size = float(np.nanmedian(g.loc[g["pnl_usd"] <= 0, "actual_size_pct"])) if (g["pnl_usd"] <= 0).any() else med_size
        if median_loser_size > 1e-9:
            recommended_correction = round(median_winner_size / median_loser_size, 3)
        else:
            recommended_correction = 1.0
        by_regime[regime] = {
            "n_trades": int(len(g)),
            "median_size_pct_equity": round(med_size * 100, 3),
            "median_winner_size_pct": round(median_winner_size * 100, 3),
            "median_loser_size_pct": round(median_loser_size * 100, 3),
            "win_rate": round(win_rate * 100, 2),
            "recommended_size_multiplier": recommended_correction,
            "interpretation": (
                f"oversize on losers — recommend ×{recommended_correction:.2f}"
                if recommended_correction < 0.95
                else f"undersize on winners — recommend ×{recommended_correction:.2f}"
                if recommended_correction > 1.05
                else "calibrated"
            ),
        }

    return {
        "available": True,
        "n_trades": int(len(df)),
        "by_regime": by_regime,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Component 5: Edge Profile
# ─────────────────────────────────────────────────────────────────────────────

def compute_edge_profile(trades: pd.DataFrame) -> dict[str, Any]:
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    df = trades.copy()
    df["regime_at_entry"] = df["regime_at_entry"].astype(str).fillna("unknown")

    bins = [-0.5, 0, 4, 24, 96, 1000]
    labels = ["instant", "intraday", "swing", "position", "trend"]
    df["holding_bucket"] = pd.cut(df["bars_held"].astype(float).fillna(0), bins=bins, labels=labels)

    buckets: list[dict[str, Any]] = []
    for (regime, asset, direction, holding), g in df.groupby(
        ["regime_at_entry", "asset", "direction", "holding_bucket"], observed=True
    ):
        if len(g) < 3:
            continue
        ret = g["pnl_pct"].astype(float)
        avg = float(ret.mean())
        sharpe = float(ret.mean() / ret.std(ddof=1) * math.sqrt(252)) if ret.std(ddof=1) > 1e-9 else 0.0
        buckets.append({
            "regime": regime,
            "asset": asset,
            "direction": direction,
            "holding": str(holding) if holding else "unknown",
            "n_trades": int(len(g)),
            "avg_return_pct": round(avg, 4),
            "sharpe": round(sharpe, 3),
            "win_rate": round(float((g["pnl_usd"] > 0).mean()) * 100, 2),
            "expected_value_pct": round(avg * len(g) / max(len(df), 1), 5),
        })

    buckets.sort(key=lambda b: b["sharpe"], reverse=True)
    positive = [b for b in buckets if b["sharpe"] > 0.3]
    negative = [b for b in buckets if b["sharpe"] < -0.3]

    return {
        "available": True,
        "n_trades": int(len(df)),
        "n_buckets": len(buckets),
        "alpha_positive": positive[:5],
        "alpha_negative": negative[-5:][::-1],
        "all_buckets": buckets[:30],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Component 6: Evolution Trajectory
# ─────────────────────────────────────────────────────────────────────────────

def compute_evolution_trajectory(trades: pd.DataFrame, snapshots: pd.DataFrame) -> dict[str, Any]:
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    df = trades.sort_values("entry_time").copy()
    n = len(df)
    window = max(10, n // 4)

    def rolling_metric(series: pd.Series) -> list[float]:
        vals = series.astype(float).values
        out: list[float] = []
        for i in range(window, n + 1, max(1, window // 2)):
            out.append(float(vals[max(0, i - window):i].mean()))
        return out

    sizing_quality = _score_sizing_quality(df)
    regime_adaptation = _score_regime_adaptation(df)
    drawdown_management = _score_drawdown_management(df)
    execution_efficiency = _score_execution_efficiency(df)
    correlation_awareness = _score_correlation_awareness(df)
    learning_velocity = _score_learning_velocity(df)

    composite = float(np.mean([
        sizing_quality, regime_adaptation, drawdown_management,
        execution_efficiency, correlation_awareness, learning_velocity
    ]))

    earlier_half = df.head(n // 2) if n >= 10 else df
    later_half = df.tail(n // 2) if n >= 10 else df
    early_sharpe = _sharpe(earlier_half["pnl_pct"])
    late_sharpe = _sharpe(later_half["pnl_pct"])
    trend = "improving" if late_sharpe > early_sharpe + 0.1 else "degrading" if late_sharpe < early_sharpe - 0.1 else "stable"

    return {
        "available": True,
        "n_trades": int(n),
        "composite_score": round(composite, 1),
        "trend": trend,
        "sharpe_first_half": round(early_sharpe, 3),
        "sharpe_second_half": round(late_sharpe, 3),
        "dimensions": {
            "sizing_quality": round(sizing_quality, 1),
            "regime_adaptation": round(regime_adaptation, 1),
            "drawdown_management": round(drawdown_management, 1),
            "execution_efficiency": round(execution_efficiency, 1),
            "correlation_awareness": round(correlation_awareness, 1),
            "learning_velocity": round(learning_velocity, 1),
        },
    }


def _sharpe(series: pd.Series) -> float:
    arr = series.astype(float).values
    if len(arr) < 2 or arr.std() < 1e-9:
        return 0.0
    return float(arr.mean() / arr.std() * math.sqrt(252))


def _score_sizing_quality(df: pd.DataFrame) -> float:
    notional = (df["entry_price"] * df["quantity"]) / df["equity_at_entry"].replace(0, np.nan)
    if notional.empty:
        return 50.0
    cv = float(notional.std() / max(notional.mean(), 1e-9))
    score = 100 * math.exp(-cv)
    return float(np.clip(score, 0, 100))


def _score_regime_adaptation(df: pd.DataFrame) -> float:
    df = df.copy()
    df["regime_at_entry"] = df["regime_at_entry"].astype(str)
    regime_count = df["regime_at_entry"].nunique()
    if regime_count <= 1:
        return 30.0
    pos_regimes = sum(1 for _, g in df.groupby("regime_at_entry") if g["pnl_pct"].mean() > 0)
    return float(np.clip(40 + 15 * pos_regimes, 0, 100))


def _score_drawdown_management(df: pd.DataFrame) -> float:
    mae = df["mae_pct"].astype(float).abs().fillna(0)
    if mae.empty:
        return 50.0
    pct90 = float(np.percentile(mae, 90))
    score = 100 - pct90 * 1000
    return float(np.clip(score, 0, 100))


def _score_execution_efficiency(df: pd.DataFrame) -> float:
    fees = df["fees_usd"].astype(float).fillna(0).abs()
    pnl = df["pnl_usd"].astype(float).fillna(0).abs()
    if pnl.sum() < 1e-9:
        return 50.0
    fee_drag = float(fees.sum() / (pnl.sum() + 1e-9))
    return float(np.clip(100 - fee_drag * 200, 0, 100))


def _score_correlation_awareness(df: pd.DataFrame) -> float:
    if "btc_corr_window" not in df.columns:
        return 50.0
    corr = df["btc_corr_window"].astype(float).fillna(0).abs()
    if corr.empty:
        return 50.0
    avg = float(corr.mean())
    score = 100 - avg * 60
    return float(np.clip(score, 0, 100))


def _score_learning_velocity(df: pd.DataFrame) -> float:
    if len(df) < 20:
        return 40.0
    ranges = np.array_split(df, 4)
    sharpes = [_sharpe(r["pnl_pct"]) for r in ranges]
    if not sharpes:
        return 50.0
    delta = sharpes[-1] - sharpes[0]
    return float(np.clip(50 + delta * 30, 0, 100))


# ─────────────────────────────────────────────────────────────────────────────
# Component 7: Failure Catalog
# ─────────────────────────────────────────────────────────────────────────────

def compute_failure_catalog(trades: pd.DataFrame, top_n: int = 10) -> dict[str, Any]:
    if len(trades) < MIN_TRADES_FOR_STATS:
        return _insufficient_component(len(trades))

    df = trades.copy()
    losers = df[df["pnl_usd"] < 0].sort_values("pnl_usd").head(top_n)
    if losers.empty:
        return {"available": True, "n_trades": int(len(df)), "failures": [], "patterns": []}

    failures = [
        {
            "trade_id": int(row["trade_id"]),
            "entry_time": row["entry_time"].isoformat() if pd.notna(row["entry_time"]) else "",
            "asset": str(row["asset"]),
            "direction": str(row["direction"]),
            "regime_at_entry": str(row["regime_at_entry"]),
            "vol_at_entry": round(_safe(row["vol_at_entry"]), 4),
            "drawdown_at_entry": round(_safe(row["drawdown_at_entry"]), 4),
            "pnl_usd": round(_safe(row["pnl_usd"]), 2),
            "pnl_pct": round(_safe(row["pnl_pct"]), 3),
            "mae_pct": round(_safe(row["mae_pct"]), 4),
            "exit_reason": str(row["exit_reason"]),
            "bars_held": int(_safe(row["bars_held"])),
        }
        for _, row in losers.iterrows()
    ]

    patterns = _failure_patterns(losers)
    return {"available": True, "n_trades": int(len(df)), "failures": failures, "patterns": patterns}


def _failure_patterns(losers: pd.DataFrame) -> list[str]:
    patterns: list[str] = []
    if losers.empty:
        return patterns

    most_common_regime = losers["regime_at_entry"].astype(str).mode()
    if not most_common_regime.empty:
        regime = most_common_regime.iloc[0]
        n_in_regime = int((losers["regime_at_entry"] == regime).sum())
        if n_in_regime >= max(3, len(losers) // 2):
            patterns.append(f"{n_in_regime} of {len(losers)} worst trades occurred in {regime} regime")

    most_common_asset = losers["asset"].astype(str).mode()
    if not most_common_asset.empty:
        a = most_common_asset.iloc[0]
        n = int((losers["asset"] == a).sum())
        if n >= max(3, len(losers) // 2):
            patterns.append(f"{n} of {len(losers)} worst trades on {a}")

    most_common_exit = losers["exit_reason"].astype(str).mode()
    if not most_common_exit.empty:
        e = most_common_exit.iloc[0]
        n = int((losers["exit_reason"] == e).sum())
        if n >= max(3, len(losers) // 2):
            patterns.append(f"{n} of {len(losers)} worst trades exited via {e}")

    avg_vol = float(losers["vol_at_entry"].astype(float).mean())
    if avg_vol > 0.6:
        patterns.append(f"average volatility at entry was elevated ({avg_vol:.2f})")

    return patterns


# ─────────────────────────────────────────────────────────────────────────────
# Maturation curve + identity summary
# ─────────────────────────────────────────────────────────────────────────────

def maturation_stage(trades: pd.DataFrame) -> dict[str, Any]:
    n = int(len(trades))
    regime_count = int(trades["regime_at_entry"].astype(str).nunique()) if len(trades) else 0
    if n < 25:
        stage = "embryonic"
        capability = "Mirror + generic Gatekeeper. No personalisation."
    elif n < 100:
        stage = "infant"
        capability = "Early behavioural patterns detected. Sparse regime map."
    elif n < 500:
        stage = "adolescent"
        capability = "Statistically significant behavioural signature. Personalised sizing corrections."
    elif n < 2000:
        stage = "mature"
        capability = "Comprehensive self-model. Per-regime calibration with meaningful samples."
    else:
        stage = "expert"
        capability = "Continuously refining; second-order patterns; degradation detection."
    return {
        "stage": stage,
        "trade_count": n,
        "regimes_observed": regime_count,
        "capability": capability,
    }


def identity_summary(
    trades: pd.DataFrame,
    factor_model: dict,
    regime_map: dict,
    edge_profile: dict,
    behavioural: dict,
) -> dict[str, Any]:
    if not factor_model.get("available"):
        return {
            "available": False,
            "summary": "insufficient data for identity inference",
            "n_trades": int(len(trades)),
            "reason": str(factor_model.get("reason") or f"need >={MIN_TRADES_FOR_STATS} trades"),
        }
    betas = factor_model["betas"]
    primary_factor = max(betas.items(), key=lambda kv: abs(kv[1]))[0]
    best_regime = ""
    if regime_map.get("available"):
        cells = regime_map["cells"]
        if cells:
            best_regime = max(cells.items(), key=lambda kv: kv[1]["sharpe"])[0]
    edge_buckets = edge_profile.get("alpha_positive", []) if edge_profile.get("available") else []
    edge_summary = ""
    if edge_buckets:
        b = edge_buckets[0]
        edge_summary = f"{b['direction']} {b['asset']} in {b['regime']} ({b['holding']} hold)"

    return {
        "available": True,
        "primary_factor": primary_factor,
        "primary_regime": best_regime,
        "edge_summary": edge_summary,
        "n_trades": int(len(trades)),
        "alpha_per_trade_pct": factor_model.get("alpha_per_trade_pct"),
    }


def compute_trading_style(trades: pd.DataFrame) -> dict[str, Any]:
    """Summarise how the strategy actually trades in backtest evidence.

    Live rows are intentionally excluded. The live brain owns post-deployment
    behaviour; the Second Brain style should explain the backtest personality
    users selected and fed into the durable brain ledger.
    """
    if "mode" in trades.columns:
        mode_values = trades["mode"].astype("string").fillna("unknown")
        backtest = trades[mode_values == "backtest"].copy()
    else:
        backtest = trades.copy()

    n_trades = int(len(backtest))
    if n_trades < MIN_TRADES_FOR_STATS:
        return {
            "available": False,
            "source": "backtest",
            "summary": "Need more backtest trades to infer this strategy's trading style.",
            "evidence_count": n_trades,
            "risk_flags": [],
            "descriptors": [],
            "source_refs": [],
            "reason": f"need >={MIN_TRADES_FOR_STATS} backtest trades",
        }

    primary_factor = _primary_backtest_factor(backtest)
    primary_regime = _most_common_text(backtest, "regime_at_entry")
    holding_style = _dominant_holding_style(backtest)
    exit_style = _most_common_text(backtest, "exit_reason")
    best_setup = _best_backtest_setup(backtest)
    sizing_style = _backtest_sizing_style(backtest)
    drawdown_behavior = _backtest_drawdown_behavior(backtest)
    risk_flags = _backtest_risk_flags(backtest)

    descriptors = _dedupe_style_descriptors([
        f"{primary_factor}-led" if primary_factor else "",
        f"{primary_regime} regime" if primary_regime else "",
        f"{holding_style} holds" if holding_style else "",
        f"exits via {exit_style}" if exit_style else "",
    ])
    style_label = ", ".join(descriptors[:3]) or "backtest-observed"
    setup_clause = f"; best observed setup is {best_setup}" if best_setup else ""
    exit_clause = f"; exits mainly via {exit_style}" if exit_style else ""
    summary = f"Backtest style is {style_label}{setup_clause}{exit_clause}."
    source_refs = _trading_style_source_refs(backtest)

    return {
        "available": True,
        "source": "backtest",
        "summary": summary,
        "evidence_count": n_trades,
        "primary_factor": primary_factor,
        "primary_regime": primary_regime,
        "best_setup": best_setup,
        "holding_style": holding_style,
        "sizing_style": sizing_style,
        "drawdown_behavior": drawdown_behavior,
        "exit_style": exit_style,
        "risk_flags": risk_flags,
        "descriptors": descriptors,
        "source_refs": source_refs,
    }


def _primary_backtest_factor(df: pd.DataFrame) -> str | None:
    factor_columns = {
        "btc": "factor_btc_beta",
        "momentum": "factor_momentum_beta",
        "meanrev": "factor_meanrev_beta",
    }
    exposures: dict[str, float] = {}
    for factor, column in factor_columns.items():
        if column not in df.columns:
            continue
        values = pd.to_numeric(df[column], errors="coerce").abs().dropna()
        if values.empty:
            continue
        exposures[factor] = float(values.mean())
    if not exposures:
        return None
    return max(exposures.items(), key=lambda item: item[1])[0]


def _trading_style_source_refs(df: pd.DataFrame) -> list[str]:
    if "strategy_id" not in df.columns:
        return []
    strategy_ids = pd.to_numeric(df["strategy_id"], errors="coerce").dropna()
    if strategy_ids.empty:
        return []
    return [f"brain:{int(strategy_ids.iloc[0])}:trading_style:backtest"]


def _most_common_text(df: pd.DataFrame, column: str) -> str | None:
    if column not in df.columns or df.empty:
        return None
    values = df[column].astype("string").fillna("").str.strip()
    values = values[values != ""]
    if values.empty:
        return None
    return str(values.mode().iloc[0])


def _holding_bucket_from_bars(bars_held: float) -> str:
    if bars_held <= 0:
        return "instant"
    if bars_held <= 4:
        return "intraday"
    if bars_held <= 24:
        return "swing"
    if bars_held <= 96:
        return "position"
    return "trend"


def _dominant_holding_style(df: pd.DataFrame) -> str | None:
    if "bars_held" not in df.columns or df.empty:
        return None
    bars = pd.to_numeric(df["bars_held"], errors="coerce").fillna(0)
    buckets = bars.map(_holding_bucket_from_bars)
    if buckets.empty:
        return None
    return str(buckets.mode().iloc[0])


def _best_backtest_setup(df: pd.DataFrame) -> str | None:
    required = {"regime_at_entry", "asset", "direction", "bars_held", "pnl_pct"}
    if not required.issubset(df.columns):
        return None
    work = df.copy()
    work["holding_style"] = pd.to_numeric(work["bars_held"], errors="coerce").fillna(0).map(_holding_bucket_from_bars)
    work["pnl_pct"] = pd.to_numeric(work["pnl_pct"], errors="coerce").fillna(0.0)
    grouped = []
    for (regime, asset, direction, holding), group in work.groupby(
        ["regime_at_entry", "asset", "direction", "holding_style"],
        observed=True,
    ):
        if len(group) < 3:
            continue
        grouped.append({
            "regime": str(regime),
            "asset": str(asset),
            "direction": str(direction),
            "holding": str(holding),
            "n": int(len(group)),
            "avg_return": float(group["pnl_pct"].mean()),
        })
    if not grouped:
        return None
    best = max(grouped, key=lambda row: (row["avg_return"], row["n"]))
    return (
        f"{best['direction']} {best['asset']} in {best['regime']} "
        f"with {best['holding']} holds"
    )


def _backtest_sizing_style(df: pd.DataFrame) -> str | None:
    required = {"entry_price", "quantity", "equity_at_entry"}
    if not required.issubset(df.columns):
        return None
    equity = pd.to_numeric(df["equity_at_entry"], errors="coerce").replace(0, np.nan)
    notional_pct = (
        pd.to_numeric(df["entry_price"], errors="coerce")
        * pd.to_numeric(df["quantity"], errors="coerce")
        / equity
    )
    notional_pct = notional_pct.dropna()
    if not len(notional_pct):
        return None
    return f"median {float(np.nanmedian(notional_pct)) * 100:.2f}% of equity"


def _backtest_drawdown_behavior(df: pd.DataFrame) -> str | None:
    required = {"entry_price", "quantity", "equity_at_entry", "drawdown_at_entry"}
    if not required.issubset(df.columns) or len(df) < MIN_TRADES_FOR_STATS:
        return None
    equity = pd.to_numeric(df["equity_at_entry"], errors="coerce").replace(0, np.nan)
    notional_pct = (
        pd.to_numeric(df["entry_price"], errors="coerce")
        * pd.to_numeric(df["quantity"], errors="coerce")
        / equity
    )
    drawdown = pd.to_numeric(df["drawdown_at_entry"], errors="coerce").fillna(0.0)
    valid = notional_pct.notna() & drawdown.notna()
    if int(valid.sum()) < 4 or float(drawdown[valid].std()) < 1e-9:
        return "stable size through drawdown"
    slope = float(np.polyfit(drawdown[valid].values, notional_pct[valid].values, 1)[0])
    if slope < -0.001:
        return "reduces size as drawdown rises"
    if slope > 0.001:
        return "adds size as drawdown rises"
    return "stable size through drawdown"


def _backtest_risk_flags(df: pd.DataFrame) -> list[str]:
    if "pnl_usd" not in df.columns:
        return []
    losses = df[pd.to_numeric(df["pnl_usd"], errors="coerce").fillna(0.0) < 0]
    if losses.empty:
        return []

    flags: list[str] = []
    regime = _most_common_text(losses, "regime_at_entry")
    exit_reason = _most_common_text(losses, "exit_reason")
    if regime:
        flags.append(f"losses cluster in {regime}")
    if exit_reason:
        flags.append(f"losses exit via {exit_reason}")
    return _dedupe_style_descriptors(flags)


def _dedupe_style_descriptors(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def prioritised_insights(
    trades: pd.DataFrame,
    factor_model: dict,
    regime_map: dict,
    sizing_calibration: dict,
    edge_profile: dict,
    failure_catalog: dict,
    evolution: dict,
) -> list[dict[str, Any]]:
    insights: list[dict[str, Any]] = []

    if sizing_calibration.get("available"):
        for regime, info in sizing_calibration["by_regime"].items():
            mult = info["recommended_size_multiplier"]
            if mult < 0.7:
                insights.append({
                    "priority": "high",
                    "category": "sizing",
                    "message": (
                        f"In {regime} regime your losers are {1/mult:.1f}× larger than your winners. "
                        f"Apply {mult:.2f}× size correction or skip {regime} entries."
                    ),
                    "evidence_n": info["n_trades"],
                })
            elif mult > 1.4:
                insights.append({
                    "priority": "medium",
                    "category": "sizing",
                    "message": (
                        f"In {regime} regime you size winners {mult:.1f}× larger than losers — "
                        f"consider scaling all entries up by {mult:.2f}× to amplify the signal."
                    ),
                    "evidence_n": info["n_trades"],
                })

    if edge_profile.get("available"):
        neg = edge_profile.get("alpha_negative") or []
        for b in neg:
            if b["sharpe"] < -0.5 and b["n_trades"] >= 5:
                insights.append({
                    "priority": "high",
                    "category": "edge",
                    "message": (
                        f"Stop trading {b['direction']} on {b['asset']} in {b['regime']} ({b['holding']} hold) "
                        f"— {b['n_trades']} trades, Sharpe {b['sharpe']:.2f}, win rate {b['win_rate']:.1f}%."
                    ),
                    "evidence_n": b["n_trades"],
                })
        pos = edge_profile.get("alpha_positive") or []
        for b in pos[:2]:
            if b["sharpe"] > 1.0 and b["n_trades"] >= 5:
                insights.append({
                    "priority": "medium",
                    "category": "edge",
                    "message": (
                        f"Concentrate on {b['direction']} {b['asset']} in {b['regime']} — "
                        f"Sharpe {b['sharpe']:.2f} over {b['n_trades']} trades is your highest-EV setup."
                    ),
                    "evidence_n": b["n_trades"],
                })

    if regime_map.get("available"):
        for regime, info in regime_map["cells"].items():
            if info["sharpe"] < -0.5 and info["trade_count"] >= 5:
                insights.append({
                    "priority": "high",
                    "category": "regime",
                    "message": (
                        f"Negative Sharpe ({info['sharpe']:.2f}) in {regime} regime over {info['trade_count']} trades. "
                        f"Add a regime filter that disables entries when {regime} is detected."
                    ),
                    "evidence_n": info["trade_count"],
                })

    if failure_catalog.get("available"):
        for pattern in failure_catalog.get("patterns", []):
            insights.append({
                "priority": "medium",
                "category": "failures",
                "message": pattern,
                "evidence_n": len(failure_catalog.get("failures", [])),
            })

    if evolution.get("available"):
        if evolution["trend"] == "degrading":
            insights.append({
                "priority": "high",
                "category": "evolution",
                "message": (
                    f"Sharpe degraded from {evolution['sharpe_first_half']:.2f} to "
                    f"{evolution['sharpe_second_half']:.2f}. Strategy may be overfitting or the regime shifted."
                ),
                "evidence_n": evolution["n_trades"],
            })

    priority_order = {"high": 0, "medium": 1, "low": 2}
    insights.sort(key=lambda x: (priority_order[x["priority"]], -x["evidence_n"]))
    return insights[:10]


# ─────────────────────────────────────────────────────────────────────────────
# Aggregator
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class FullBrain:
    strategy_id: int
    maturation: dict
    evidence: dict
    trading_style: dict
    identity: dict
    factor_model: dict
    behavioural_signature: dict
    regime_map: dict
    sizing_calibration: dict
    edge_profile: dict
    evolution_trajectory: dict
    failure_catalog: dict
    insights: list[dict] = field(default_factory=list)
    last_updated: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "maturation": self.maturation,
            "evidence": self.evidence,
            "trading_style": self.trading_style,
            "identity": self.identity,
            "factor_model": self.factor_model,
            "behavioural_signature": self.behavioural_signature,
            "regime_map": self.regime_map,
            "sizing_calibration": self.sizing_calibration,
            "edge_profile": self.edge_profile,
            "evolution_trajectory": self.evolution_trajectory,
            "failure_catalog": self.failure_catalog,
            "insights": self.insights,
            "last_updated": self.last_updated,
        }


def compute_full_brain(strategy_id: int, trades: pd.DataFrame, snapshots: pd.DataFrame | None = None) -> FullBrain:
    snapshots = snapshots if snapshots is not None else pd.DataFrame()
    factor = compute_factor_model(trades)
    behav = compute_behavioural_signature(trades)
    regime = compute_regime_map(trades)
    sizing = compute_sizing_calibration(trades)
    edge = compute_edge_profile(trades)
    evo = compute_evolution_trajectory(trades, snapshots)
    fail = compute_failure_catalog(trades)
    matur = maturation_stage(trades)
    style = compute_trading_style(trades)
    ident = identity_summary(trades, factor, regime, edge, behav)
    insights = prioritised_insights(trades, factor, regime, sizing, edge, fail, evo)

    return FullBrain(
        strategy_id=strategy_id,
        maturation=matur,
        evidence=_evidence_summary(trades),
        trading_style=style,
        identity=ident,
        factor_model=factor,
        behavioural_signature=behav,
        regime_map=regime,
        sizing_calibration=sizing,
        edge_profile=edge,
        evolution_trajectory=evo,
        failure_catalog=fail,
        insights=insights,
        last_updated=datetime.now(timezone.utc).isoformat(),
    )
