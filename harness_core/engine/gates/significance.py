"""gate_significance: autocorr-corrected t-stat on mean OOS return must exceed threshold."""
from __future__ import annotations

import numpy as np

from harness_core.engine.gates.base import GateResult
from harness_core.engine.stats.significance import t_stat_mean
from harness_core.engine.walkforward.report import WalkForwardReport


def gate_significance(wfr: WalkForwardReport, min_t_stat: float = 2.0) -> GateResult:
    returns = np.asarray(wfr.total_oos_returns, dtype=float)
    if returns.size < 30:
        return GateResult(
            name="significance",
            passed=False,
            detail=f"Only {returns.size} OOS observations — too few for significance test.",
            metric={"n_observations": int(returns.size)},
            remediation="Lengthen the backtest range or lower entry threshold to gather more returns.",
        )
    ts = t_stat_mean(returns, autocorr_correct=True)
    passed = ts.t_stat >= min_t_stat
    return GateResult(
        name="significance",
        passed=passed,
        detail=f"t-stat {ts.t_stat:.2f} (autocorr-corrected, p={ts.p_value:.4f}); target t≥{min_t_stat:.1f} (one-sided, positive edge)",
        metric={"t_stat": ts.t_stat, "p_value": ts.p_value, "min_t": min_t_stat, "effective_n": ts.effective_n},
        remediation=None if passed else "Returns aren't distinguishable from noise. Look for a stronger edge or filter to higher-conviction signals.",
    )
