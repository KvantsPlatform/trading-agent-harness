"""Decompose strategy returns against known factors via OLS regression."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Literal
import numpy as np
import pandas as pd


@dataclass
class FactorDecomposition:
    factor_betas: dict[str, float]
    factor_pvalues: dict[str, float]
    r_squared: float
    residual_alpha_sharpe: float
    interpretation: str
    flag: Literal["pure_alpha", "factor_levered", "noise"]


def decompose_returns(
    strategy_returns: np.ndarray | pd.Series,
    factor_returns: pd.DataFrame,
) -> FactorDecomposition:
    """OLS strategy ~ factors + intercept. Returns betas, p-values, R², residual alpha Sharpe, verdict."""
    if isinstance(strategy_returns, pd.Series):
        y = strategy_returns.dropna().to_numpy(dtype=float)
        X = factor_returns.loc[strategy_returns.dropna().index].to_numpy(dtype=float)
    else:
        y = np.asarray(strategy_returns, dtype=float)
        X = factor_returns.to_numpy(dtype=float)
    if len(y) != len(X):
        m = min(len(y), len(X))
        y = y[:m]; X = X[:m]

    n, k = X.shape
    factor_names = list(factor_returns.columns)
    if n < k + 2:
        return FactorDecomposition(
            factor_betas={c: 0.0 for c in factor_names},
            factor_pvalues={c: 1.0 for c in factor_names},
            r_squared=0.0, residual_alpha_sharpe=0.0,
            interpretation="insufficient data for factor regression", flag="noise",
        )

    X_with_const = np.column_stack([np.ones(n), X])
    try:
        beta_all, *_ = np.linalg.lstsq(X_with_const, y, rcond=None)
    except np.linalg.LinAlgError:
        return FactorDecomposition(
            factor_betas={c: 0.0 for c in factor_names},
            factor_pvalues={c: 1.0 for c in factor_names},
            r_squared=0.0, residual_alpha_sharpe=0.0,
            interpretation="OLS failed", flag="noise",
        )
    betas = beta_all[1:]
    y_pred = X_with_const @ beta_all
    residuals = y - y_pred
    rss = float((residuals ** 2).sum())
    tss = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - rss / tss if tss > 0 else 0.0

    sigma2_hat = rss / (n - k - 1) if n > k + 1 else 1.0
    try:
        cov = sigma2_hat * np.linalg.inv(X_with_const.T @ X_with_const)
        se = np.sqrt(np.diag(cov))[1:]
        from scipy import stats as scistats
        t_stats = betas / se
        pvals = 2 * (1 - scistats.t.cdf(np.abs(t_stats), df=n - k - 1))
    except (np.linalg.LinAlgError, ValueError):
        pvals = np.ones(k)

    residual_sharpe = float(residuals.mean() / residuals.std(ddof=1)) if residuals.std(ddof=1) > 0 else 0.0
    factor_betas = {c: float(b) for c, b in zip(factor_names, betas)}
    factor_pvalues = {c: float(p) for c, p in zip(factor_names, pvals)}

    max_abs_beta = max((abs(b) for b in factor_betas.values()), default=0.0)
    if max_abs_beta >= 0.5:
        flag: Literal["pure_alpha", "factor_levered", "noise"] = "factor_levered"
        interp = (f"Strategy is {max_abs_beta:.2f}-beta on a known factor. "
                  f"Residual alpha Sharpe is {residual_sharpe:.2f}. "
                  f"Consider whether this beats buying the factor.")
    elif residual_sharpe >= 0.5 and max_abs_beta < 0.3:
        flag = "pure_alpha"
        interp = (f"Residual alpha Sharpe {residual_sharpe:.2f} after factor regression; "
                  f"no strong factor exposure (max |β|={max_abs_beta:.2f}).")
    else:
        flag = "noise"
        interp = f"Residual alpha Sharpe {residual_sharpe:.2f}; R²={r2:.2f}. Unclear edge."

    return FactorDecomposition(
        factor_betas=factor_betas, factor_pvalues=factor_pvalues,
        r_squared=float(r2), residual_alpha_sharpe=residual_sharpe,
        interpretation=interp, flag=flag,
    )
