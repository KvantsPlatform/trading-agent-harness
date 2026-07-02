"""Compute a metric only on rows matching a given regime label."""
from __future__ import annotations
from typing import Any, Literal
import numpy as np
import pandas as pd


def compute_regime_conditional_metric(
    df: pd.DataFrame, *, regime: str,
    metric: Literal["mean", "std", "mean_reversion_halflife"],
    regime_col: str = "regime", target_col: str = "returns",
) -> dict[str, Any]:
    subset = df[df[regime_col] == regime][target_col].dropna()
    n = int(len(subset))
    if n == 0:
        return {"regime": regime, "metric": metric, "value": 0.0, "n_observations": 0}
    if metric == "mean":
        value = float(subset.mean())
    elif metric == "std":
        value = float(subset.std(ddof=1)) if n > 1 else 0.0
    elif metric == "mean_reversion_halflife":
        x = subset.to_numpy(dtype=float)
        if n < 10 or x.std() == 0:
            value = 0.0
        else:
            x_lag = x[:-1]; x_now = x[1:]
            phi = float(np.cov(x_now, x_lag, ddof=0)[0, 1] / np.var(x_lag))
            value = float(-np.log(2) / np.log(phi)) if 0 < phi < 1 else 0.0
    else:
        value = 0.0
    return {"regime": regime, "metric": metric, "value": value, "n_observations": n}
