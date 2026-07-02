"""Aggregate target series across windows around event indices."""
from __future__ import annotations
from typing import Any
import numpy as np
import pandas as pd


def compute_event_response(
    df: pd.DataFrame, *, target_col: str, event_indices: pd.Series,
    window_before: int, window_after: int,
) -> dict[str, Any]:
    target = df[target_col].to_numpy(dtype=float)
    n = len(target)
    paths: list[np.ndarray] = []
    for idx in event_indices:
        lo = idx - window_before
        hi = idx + window_after + 1
        if lo < 0 or hi > n:
            continue
        paths.append(target[lo:hi])
    if not paths:
        return {"n_events": 0, "mean_path": [], "std_path": [],
                "window_before": window_before, "window_after": window_after}
    arr = np.stack(paths)
    return {
        "n_events": int(len(paths)),
        "mean_path": arr.mean(axis=0).tolist(),
        "std_path": arr.std(axis=0, ddof=1).tolist() if len(paths) > 1 else [0.0] * arr.shape[1],
        "window_before": window_before, "window_after": window_after,
    }
