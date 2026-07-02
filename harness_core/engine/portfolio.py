"""Portfolio / strategy-of-strategies composition layer.

Composes the per-bar equity curves of N *already-run* single backtests into one
risk-weighted blended book. This is a **post-hoc analytics composition**, NOT a
new market simulation — so it sidesteps the engine/Nautilus path entirely and
just blends return series.

It is the engine behind curriculum lesson 33 ("Build a Portfolio") and PC-10
(the factor bake-off): show that combining *uncorrelated* sleeves yields a
portfolio whose Sharpe beats every sleeve and whose drawdown is lower, because
the sleeves' bad days don't line up.

Outputs (per `compose_portfolio`):
- `equity_curve`     : blended per-bar equity (seeded at `initial_capital`)
- `metrics`          : standard metrics via `_compute_metrics` (Sharpe/DD/return)
- `weights`          : the resolved per-sleeve weights (sum to 1)
- `correlation`      : the K×K return-correlation matrix (the diversification map)
- `diversification_ratio` : Σ wᵢσᵢ / σ_portfolio  (>1 ⇒ real diversification)

Weighting modes: 'equal' (1/N), 'inverse_vol' (risk-parity wᵢ ∝ 1/σᵢ — the
lesson-33 "size by risk, not capital" rule), 'manual' (caller-supplied weights).

Sleeves are aligned on the union calendar (missing bars = flat = 0 return).
For comparable Sharpe, compose sleeves of the SAME timeframe (metrics annualise
with the engine's standard √252, matching every single-strategy backtest).
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from harness_core.engine.backtest import _compute_metrics


def _returns_frame(sleeves: list[tuple[str, list[dict[str, Any]]]]) -> pd.DataFrame:
    """Build a (bars × sleeves) per-bar return frame from each sleeve's equity curve."""
    series: dict[str, pd.Series] = {}
    for name, equity_curve in sleeves:
        if not equity_curve:
            continue
        s = pd.Series(
            {p["timestamp"][:19]: float(p["equity"]) for p in equity_curve},
            dtype=float,
        )
        s = s[~s.index.duplicated(keep="last")].sort_index()
        series[name] = s.pct_change()
    if not series:
        return pd.DataFrame()
    # Union calendar; a sleeve with no bar at time t simply contributes a flat 0.
    return pd.DataFrame(series).sort_index()


def _resolve_weights(rdf: pd.DataFrame, weighting: str,
                     weights: dict[str, float] | None) -> np.ndarray:
    names = list(rdf.columns)
    if weighting == "manual" and weights:
        w = np.array([float(weights.get(n, 0.0)) for n in names], dtype=float)
    elif weighting == "inverse_vol":
        vol = rdf.std()
        inv = np.array([0.0 if (v is None or v == 0 or np.isnan(v)) else 1.0 / v
                        for v in vol.values], dtype=float)
        w = inv
    else:  # equal
        w = np.ones(len(names), dtype=float)
    if w.sum() <= 0:
        w = np.ones(len(names), dtype=float)
    return w / w.sum()


def compose_portfolio(
    sleeves: list[tuple[str, list[dict[str, Any]]]],
    *,
    weighting: str = "equal",
    weights: dict[str, float] | None = None,
    initial_capital: float = 10_000.0,
) -> dict[str, Any]:
    """Blend N single-strategy equity curves into one portfolio book.

    `sleeves` is a list of (name, equity_curve) where equity_curve is the
    `BacktestResult.equity_curve` of an already-run backtest.
    """
    # Clear contract error up front: a dict like {"name":..., "equity_curve":...}
    # would otherwise unpack to its keys and fail deep in _returns_frame with a
    # cryptic "string indices must be integers" TypeError.
    for i, s in enumerate(sleeves):
        if isinstance(s, dict) or not isinstance(s, (tuple, list)) or len(s) != 2:
            raise TypeError(
                f"sleeve[{i}] must be a (name, equity_curve) pair, got {type(s).__name__}; "
                "pass [(name, result.equity_curve), ...]."
            )
    rdf = _returns_frame(sleeves)
    if rdf.empty or rdf.shape[1] == 0:
        return {"error": "no_sleeves", "metrics": {"total_return_pct": 0, "trade_count": 0}}

    rdf = rdf.fillna(0.0)
    names = list(rdf.columns)
    w = _resolve_weights(rdf, weighting, weights)

    port_ret = (rdf.values * w).sum(axis=1)
    eq = initial_capital * np.cumprod(1.0 + port_ret)
    peak = np.maximum.accumulate(eq)
    dd = np.where(peak > 0, (peak - eq) / peak * 100.0, 0.0)
    curve = [
        {"timestamp": str(rdf.index[i]), "equity": float(eq[i]),
         "drawdown_pct": float(dd[i])}
        for i in range(len(eq))
    ]

    metrics = _compute_metrics(initial_capital, float(eq[-1]), curve, [])

    # Diversification ratio: weighted-average sleeve vol / portfolio vol.
    sleeve_vol = rdf.std().values  # per-bar; ratio is unit-free so annualisation cancels
    port_vol = float(port_ret.std())
    wavg_vol = float((w * sleeve_vol).sum())
    div_ratio = round(wavg_vol / port_vol, 3) if port_vol > 0 else None

    corr = rdf.corr().round(3)
    correlation = {a: {b: (None if np.isnan(corr.loc[a, b]) else float(corr.loc[a, b]))
                       for b in names} for a in names}

    return {
        "sleeves": names,
        "weighting": weighting,
        "weights": {n: round(float(wi), 4) for n, wi in zip(names, w)},
        "metrics": metrics,
        "diversification_ratio": div_ratio,
        "correlation": correlation,
        "equity_curve": curve,
    }
