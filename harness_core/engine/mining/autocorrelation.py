"""Autocorrelation of returns at specified lags."""
from __future__ import annotations
from typing import Any
import numpy as np
import pandas as pd
from scipy import stats as scistats


def compute_autocorrelation(returns: pd.Series, lags: list[int]) -> dict[str, dict[str, Any]]:
    """For each lag k, compute autocorrelation + p-value (Bartlett SE)."""
    r = returns.dropna().to_numpy(dtype=float)
    n = len(r)
    r_centered = r - r.mean()
    var = (r_centered ** 2).mean()
    if var == 0:
        return {str(k): {"acf": 0.0, "p_value": 1.0, "n_obs": int(n)} for k in lags}
    out: dict[str, dict[str, Any]] = {}
    for k in lags:
        if k >= n:
            out[str(k)] = {"acf": 0.0, "p_value": 1.0, "n_obs": int(n)}
            continue
        acf_k = float((r_centered[:n-k] * r_centered[k:]).mean() / var)
        se = 1.0 / np.sqrt(n)
        z = acf_k / se if se > 0 else 0.0
        p = 2 * (1 - scistats.norm.cdf(abs(z)))
        out[str(k)] = {"acf": acf_k, "p_value": float(p), "n_obs": int(n)}
    return out
