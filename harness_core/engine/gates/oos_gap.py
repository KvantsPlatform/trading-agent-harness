"""gate_oos_gap: IS Sharpe minus OOS Sharpe must stay below threshold."""
from __future__ import annotations

from harness_core.engine.gates.base import GateResult
from harness_core.engine.walkforward.report import WalkForwardReport


def gate_oos_gap(wfr: WalkForwardReport, max_sharpe_gap: float = 0.5) -> GateResult:
    gap = wfr.is_oos_gap_sharpe
    passed = gap <= max_sharpe_gap
    return GateResult(
        name="oos-gap",
        passed=passed,
        detail=f"IS-OOS Sharpe gap {gap:.2f} (target ≤{max_sharpe_gap:.2f}); mean OOS Sharpe {wfr.mean_oos_sharpe:.2f}",
        metric={"is_oos_gap": gap, "max_gap": max_sharpe_gap, "mean_oos_sharpe": wfr.mean_oos_sharpe},
        remediation=None if passed else "Reduce parameter count, simplify the graph, or use a longer training window.",
    )
