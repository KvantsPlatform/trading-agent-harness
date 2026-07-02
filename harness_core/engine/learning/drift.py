"""Production-vs-backtest drift detection with rolling window + cause attribution."""
from __future__ import annotations
from typing import Any
import numpy as np


def check_drift(
    runtime_return_pct: float | None = None,
    backtest_return_pct: float | None = None,
    *,
    runtime_rolling_sharpes: list[float] | None = None,
    backtest_rolling_sharpes_distribution: list[float] | None = None,
    pass_relative_gap: float = 0.30,
    fail_relative_gap: float = 0.60,
) -> dict[str, Any]:
    """Drift detection with two complementary modes.

    Total-return mode: compares cumulative return.
    Rolling-window mode: live trailing Sharpe distribution vs backtest rolling Sharpes.
    """
    if runtime_return_pct is None or backtest_return_pct is None or backtest_return_pct == 0:
        return {"status": "INSUFFICIENT_DATA", "reason": "need both runtime and backtest return %"}

    relative_drift = (runtime_return_pct - backtest_return_pct) / abs(backtest_return_pct)
    absolute_relative_drift = abs(relative_drift)

    result: dict[str, Any] = {
        "runtime_return_pct": runtime_return_pct,
        "backtest_return_pct": backtest_return_pct,
        "relative_drift_pct": relative_drift * 100.0,
        "absolute_drift_pct": absolute_relative_drift * 100.0,
    }

    if runtime_rolling_sharpes and backtest_rolling_sharpes_distribution:
        runtime_mean = float(np.mean(runtime_rolling_sharpes))
        backtest_mean = float(np.mean(backtest_rolling_sharpes_distribution))
        backtest_arr = np.asarray(backtest_rolling_sharpes_distribution)
        percentile = float((backtest_arr <= runtime_mean).sum() / len(backtest_arr))
        result["rolling_sharpe_runtime_mean"] = runtime_mean
        result["rolling_sharpe_backtest_mean"] = backtest_mean
        result["rolling_sharpe_percentile"] = percentile

        if percentile < 0.05:
            result["status"] = "FAIL"
            result["reason"] = (f"live rolling-Sharpe mean {runtime_mean:.2f} below 5th percentile of "
                                f"backtested distribution (mean {backtest_mean:.2f})")
            return result
        if percentile < 0.20:
            result["status"] = "WARNING"
            result["reason"] = (f"live rolling-Sharpe mean {runtime_mean:.2f} in bottom 20% of "
                                f"backtested distribution")
            return result

    if absolute_relative_drift <= pass_relative_gap:
        result["status"] = "PASS"
        result["reason"] = f"runtime return within {pass_relative_gap*100:.0f}% of backtest"
    elif absolute_relative_drift <= fail_relative_gap:
        result["status"] = "WARNING"
        result["reason"] = (f"runtime return drifted {absolute_relative_drift*100:.0f}% vs backtest")
    else:
        result["status"] = "FAIL"
        result["reason"] = f"runtime return drifted {absolute_relative_drift*100:.0f}% vs backtest"
    return result


def attribute_drift(
    *,
    runtime_return_pct: float,
    backtest_return_pct: float,
    realized_fee_bps: float | None,
    modeled_cost_bps: float | None,
    realized_slippage_bps: float | None,
    modeled_slippage_bps: float | None,
    n_trades: int,
) -> dict[str, Any]:
    """Decompose drift into slippage / cost / regime shares."""
    total_drift_bps = (runtime_return_pct - backtest_return_pct) * 100.0
    total_abs = abs(total_drift_bps)

    slip_drag_bps = 0.0
    if realized_slippage_bps is not None and modeled_slippage_bps is not None:
        slip_drag_bps = -(realized_slippage_bps - modeled_slippage_bps) * n_trades

    cost_drag_bps = 0.0
    if realized_fee_bps is not None and modeled_cost_bps is not None:
        cost_drag_bps = -(realized_fee_bps - modeled_cost_bps) * n_trades

    regime_drag_bps = total_drift_bps - slip_drag_bps - cost_drag_bps

    if total_abs < 1e-6:
        return {
            "slippage_share_pct": 0.0, "cost_share_pct": 0.0,
            "regime_share_pct": 0.0, "total_drift_bps": 0.0,
            "interpretation": "no meaningful drift to attribute",
        }

    slip_share = abs(slip_drag_bps) / total_abs * 100.0
    cost_share = abs(cost_drag_bps) / total_abs * 100.0
    regime_share = abs(regime_drag_bps) / total_abs * 100.0
    total_share = slip_share + cost_share + regime_share
    if total_share > 0:
        slip_share = slip_share / total_share * 100.0
        cost_share = cost_share / total_share * 100.0
        regime_share = regime_share / total_share * 100.0

    dominant = max(
        ("slippage", slip_share), ("cost", cost_share), ("regime", regime_share),
        key=lambda kv: kv[1],
    )
    interp = (f"drift is {dominant[1]:.0f}% {dominant[0]}-driven "
              f"(slippage {slip_share:.0f}% / cost {cost_share:.0f}% / regime {regime_share:.0f}%)")

    return {
        "slippage_share_pct": slip_share, "cost_share_pct": cost_share,
        "regime_share_pct": regime_share, "total_drift_bps": total_drift_bps,
        "slippage_drag_bps": slip_drag_bps, "cost_drag_bps": cost_drag_bps,
        "regime_drag_bps": regime_drag_bps, "dominant_factor": dominant[0],
        "interpretation": interp,
    }
