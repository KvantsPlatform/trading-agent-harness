"""Block bootstrap with Politis-White automatic block-size selection.

Block bootstrap preserves serial dependence in returns by resampling contiguous
blocks rather than individual observations. Politis-White (2004) chooses block
length adaptively from the data's autocorrelation structure.
"""
from __future__ import annotations

from typing import Literal

import numpy as np


def politis_white_block_size(returns: np.ndarray) -> int:
    """Politis-White (2004) optimal block-length estimator.

    Estimates the autocorrelation horizon, then sets
    block size = ceil(2 * M^(1/3) * n^(1/3)). Falls back to 1/3 * sqrt(n)
    if estimation is degenerate.
    """
    r = np.asarray(returns, dtype=np.float64).ravel()
    n = len(r)
    if n < 20:
        return max(1, n // 4)

    K = max(8, int(np.floor(8.0 * np.log10(n))))
    K = min(K, n // 4)
    r_centered = r - r.mean()
    variance = (r_centered ** 2).mean()
    if variance == 0:
        return max(1, int(np.floor(np.sqrt(n / 3))))

    acf = np.array([
        (r_centered[: n - k] * r_centered[k:]).mean() / variance
        for k in range(1, K + 1)
    ])

    threshold = 2.0 * np.sqrt(np.log10(n) / n)
    m0 = max(2, int(np.floor(np.sqrt(np.log10(n)))))
    M = K
    for k in range(K - m0):
        if all(abs(acf[k + j]) < threshold for j in range(m0)):
            M = k
            break

    if M < 1:
        return max(1, int(np.floor(np.sqrt(n / 3))))
    b = int(np.ceil(2.0 * (M ** (1.0 / 3.0)) * (n ** (1.0 / 3.0))))
    return max(1, min(b, n // 2))


def block_bootstrap(
    returns: np.ndarray,
    n: int = 1000,
    block_size: int | Literal["auto"] = "auto",
    random_seed: int | None = None,
) -> np.ndarray:
    """Return n bootstrap resamples of `returns` using circular block bootstrap.

    Output shape: (n, len(returns)).
    """
    r = np.asarray(returns, dtype=np.float64).ravel()
    L = len(r)
    if block_size == "auto":
        b = politis_white_block_size(r)
    else:
        b = int(block_size)
    b = max(1, min(b, L))

    rng = np.random.default_rng(random_seed)
    n_blocks = int(np.ceil(L / b))
    out = np.empty((n, L), dtype=np.float64)
    for i in range(n):
        starts = rng.integers(0, L, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + b) % L for s in starts])[:L]
        out[i] = r[idx]
    return out
