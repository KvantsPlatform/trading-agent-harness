"""Compare conditional vs unconditional moments."""
from __future__ import annotations
from typing import Any
import numpy as np
import pandas as pd
from scipy import stats as scistats


def compute_conditional_moment(
    df: pd.DataFrame, *, condition_col: str, target_col: str,
) -> dict[str, Any]:
    """df[condition_col] boolean. Returns conditional vs unconditional mean stats."""
    mask = df[condition_col].astype(bool)
    target = df[target_col].dropna()
    cond = target[mask].to_numpy(dtype=float)
    if len(cond) == 0:
        return {"n_observations": 0, "conditional_mean": 0.0,
                "unconditional_mean": float(target.mean()), "conditional_std": 0.0,
                "t_stat": 0.0, "p_value": 1.0, "hit_rate": 0.0}
    uncond_mean = float(target.mean())
    cmean = float(cond.mean())
    cstd = float(cond.std(ddof=1)) if len(cond) > 1 else 0.0
    if cstd > 0:
        t = (cmean - uncond_mean) / (cstd / np.sqrt(len(cond)))
        p = 2 * (1 - scistats.t.cdf(abs(t), df=len(cond) - 1))
    else:
        t, p = 0.0, 1.0
    hit_rate = float((cond > 0).mean())
    return {
        "n_observations": int(len(cond)), "conditional_mean": cmean,
        "unconditional_mean": uncond_mean, "conditional_std": cstd,
        "t_stat": float(t), "p_value": float(p), "hit_rate": hit_rate,
    }
