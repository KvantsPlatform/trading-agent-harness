"""Bootstrap distribution of cumulative PnL for visualization / drawdown analysis."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from harness_core.engine.stats.bootstrap import block_bootstrap


@dataclass
class BootstrapDistribution:
    cumulative_returns: np.ndarray
    median: float
    q05: float
    q95: float
    n_bootstrap: int
    block_size: int


def bootstrap_pnl(
    returns: np.ndarray,
    n: int = 1000,
    block_size: int | Literal["auto"] = "auto",
    random_seed: int | None = 42,
) -> BootstrapDistribution:
    r = np.asarray(returns, dtype=np.float64).ravel()
    boots = block_bootstrap(r, n=n, block_size=block_size, random_seed=random_seed)
    cum_returns = boots.sum(axis=1)
    return BootstrapDistribution(
        cumulative_returns=cum_returns,
        median=float(np.median(cum_returns)),
        q05=float(np.quantile(cum_returns, 0.05)),
        q95=float(np.quantile(cum_returns, 0.95)),
        n_bootstrap=n,
        block_size=block_size if isinstance(block_size, int) else len(r) // 10,
    )
