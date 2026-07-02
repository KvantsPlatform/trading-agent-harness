"""Cross-correlation of leader vs follower at specified lags."""
from __future__ import annotations
from typing import Any
import numpy as np
import pandas as pd


def compute_cross_asset_lag(
    df: pd.DataFrame, *, leader_col: str, follower_col: str, lags: list[int],
) -> dict[str, dict[str, Any]]:
    leader = df[leader_col].to_numpy(dtype=float)
    follower = df[follower_col].to_numpy(dtype=float)
    n = len(leader)
    out: dict[str, dict[str, Any]] = {}
    for k in lags:
        if k >= n or k < 0:
            out[str(k)] = {"correlation": 0.0, "n_obs": 0, "lag": k}
            continue
        a = leader[:n-k]; b = follower[k:]
        if a.std() == 0 or b.std() == 0:
            out[str(k)] = {"correlation": 0.0, "n_obs": int(len(a)), "lag": k}
            continue
        corr = float(np.corrcoef(a, b)[0, 1])
        out[str(k)] = {"correlation": corr, "n_obs": int(len(a)), "lag": k}
    return out
