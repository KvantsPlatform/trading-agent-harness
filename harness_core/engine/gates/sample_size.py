"""gate_sample_size: minimum OOS trade count for statistical confidence."""
from __future__ import annotations

from harness_core.engine.gates.base import GateResult
from harness_core.engine.walkforward.report import WalkForwardReport


def gate_sample_size(wfr: WalkForwardReport, min_trades: int = 20) -> GateResult:
    n = wfr.total_oos_trades
    passed = n >= min_trades
    detail = f"{n} OOS trades across {len(wfr.windows)} windows (target ≥{min_trades})"
    return GateResult(
        name="sample-size",
        passed=passed,
        detail=detail,
        metric={"oos_trades": n, "min_trades": min_trades, "windows": len(wfr.windows)},
        remediation=None if passed else "Lower entry threshold or lengthen the backtest range to gather more trades.",
    )
