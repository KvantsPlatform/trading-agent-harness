"""gate_leverage: leverage × max_dd_pct must stay below cap."""
from __future__ import annotations

from typing import Any

from harness_core.engine.gates.base import GateResult
from harness_core.engine.walkforward.report import WalkForwardReport


def _max_leverage(graph: dict[str, Any]) -> float:
    lev = 1.0
    for node in graph.get("nodes", []):
        params = (node.get("data") or {}).get("params", {}) or {}
        try:
            lev = max(lev, float(params.get("leverage", 1.0)))
        except (TypeError, ValueError):
            continue
    return lev


def gate_leverage(graph: dict[str, Any], wfr: WalkForwardReport, cap: float = 100.0) -> GateResult:
    leverage = _max_leverage(graph)
    max_dd_pct = max((w.test_max_dd for w in wfr.windows), default=0.0) * 100.0
    product = leverage * max_dd_pct
    passed = product <= cap
    return GateResult(
        name="leverage",
        passed=passed,
        detail=f"leverage {leverage:.1f}× × max_dd {max_dd_pct:.1f}% = {product:.1f} (cap {cap:.0f})",
        metric={"leverage": leverage, "max_dd_pct": max_dd_pct, "product": product, "cap": cap},
        remediation=None if passed else "Reduce leverage or add a regime filter that cuts trades during high-volatility periods.",
    )
