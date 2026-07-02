"""Sharpe ratio with bootstrap CI, autocorr-corrected t-stat, permutation test.

Sharpe is per-period (mean/std). Annualization left to callers. Tests target per-period.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from scipy import stats as scistats

from harness_core.engine.stats.bootstrap import block_bootstrap, politis_white_block_size


@dataclass
class SharpeCI:
    sharpe: float
    ci_lower: float
    ci_upper: float
    alpha: float
    n_bootstrap: int
    block_size: int


@dataclass
class TStatResult:
    t_stat: float
    p_value: float
    df: int
    autocorr_corrected: bool
    effective_n: float


@dataclass
class PermutationResult:
    real_sharpe: float
    permuted_sharpes: np.ndarray
    percentile: float
    n_permutations: int


def _sharpe(returns: np.ndarray) -> float:
    r = np.asarray(returns)
    sd = r.std(ddof=1)
    if sd == 0:
        return 0.0
    return float(r.mean() / sd)


def sharpe_with_ci(
    returns: np.ndarray,
    alpha: float = 0.05,
    n_bootstrap: int = 2000,
    block_size: int | Literal["auto"] = "auto",
    random_seed: int | None = 42,
) -> SharpeCI:
    r = np.asarray(returns, dtype=np.float64).ravel()
    sharpe = _sharpe(r)
    if block_size == "auto":
        b = politis_white_block_size(r)
    else:
        b = int(block_size)
    boots = block_bootstrap(r, n=n_bootstrap, block_size=b, random_seed=random_seed)
    boot_sharpes = np.apply_along_axis(_sharpe, 1, boots)
    lo = float(np.quantile(boot_sharpes, alpha / 2))
    hi = float(np.quantile(boot_sharpes, 1 - alpha / 2))
    return SharpeCI(sharpe=sharpe, ci_lower=lo, ci_upper=hi, alpha=alpha, n_bootstrap=n_bootstrap, block_size=b)


def _newey_west_se(returns: np.ndarray, lag: int) -> float:
    """Newey-West HAC standard error for the mean."""
    r = returns - returns.mean()
    n = len(r)
    gamma0 = (r ** 2).sum() / n
    s = gamma0
    for k in range(1, lag + 1):
        w = 1.0 - k / (lag + 1)
        gamma_k = (r[: n - k] * r[k:]).sum() / n
        s += 2.0 * w * gamma_k
    return float(np.sqrt(max(s, 0) / n))


def t_stat_mean(returns: np.ndarray, autocorr_correct: bool = True) -> TStatResult:
    r = np.asarray(returns, dtype=np.float64).ravel()
    n = len(r)
    mean = r.mean()
    if autocorr_correct:
        lag = max(1, int(np.floor(4 * (n / 100.0) ** (2.0 / 9.0))))
        se = _newey_west_se(r, lag)
        effective_n = (r.std(ddof=1) / se) ** 2 if se > 0 else float(n)
    else:
        se = r.std(ddof=1) / np.sqrt(n)
        effective_n = float(n)
    if se == 0:
        return TStatResult(t_stat=0.0, p_value=1.0, df=n - 1, autocorr_corrected=autocorr_correct, effective_n=effective_n)
    t = mean / se
    p = 2 * (1 - scistats.t.cdf(abs(t), df=n - 1))
    return TStatResult(t_stat=float(t), p_value=float(p), df=n - 1, autocorr_corrected=autocorr_correct, effective_n=effective_n)


def permutation_test(
    returns: np.ndarray,
    n_permutations: int = 1000,
    random_seed: int | None = 42,
) -> PermutationResult:
    r = np.asarray(returns, dtype=np.float64).ravel()
    rng = np.random.default_rng(random_seed)
    real = _sharpe(r)
    perm = np.empty(n_permutations)
    for i in range(n_permutations):
        signs = rng.choice([-1.0, 1.0], size=len(r))
        perm[i] = _sharpe(r * signs)
    pct = float((perm < real).sum() / n_permutations)
    return PermutationResult(real_sharpe=real, permuted_sharpes=perm, percentile=pct, n_permutations=n_permutations)
