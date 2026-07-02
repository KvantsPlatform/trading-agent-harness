"""gate_lookahead: static pattern check on graph for known leak patterns."""
from __future__ import annotations

from typing import Any

from harness_core.engine.gates.base import GateResult


LEAK_PATTERNS = [
    ("negative input_offset", lambda params: float(params.get("input_offset", 0)) < 0),
    ("use_current_close on entry", lambda params: bool(params.get("use_current_close")) and bool(params.get("is_entry"))),
    ("future_lookback_bars", lambda params: any(k.startswith("future_") for k in params)),
]


def gate_lookahead(graph: dict[str, Any]) -> GateResult:
    violations: list[dict[str, Any]] = []
    for node in graph.get("nodes", []):
        params = (node.get("data") or {}).get("params", {}) or {}
        for pattern_name, predicate in LEAK_PATTERNS:
            try:
                if predicate(params):
                    violations.append({"node_id": node.get("id"), "type": node.get("type"), "pattern": pattern_name})
            except (ValueError, TypeError):
                continue
    passed = len(violations) == 0
    if passed:
        return GateResult(name="lookahead", passed=True, detail="No known static leak patterns (static lint only — does NOT prove absence of look-ahead; verify with an out-of-sample/forward re-simulation)", metric={"violations": []}, remediation=None)
    detail = f"{len(violations)} look-ahead violation(s): " + ", ".join(f"{v['node_id']} ({v['pattern']})" for v in violations)
    return GateResult(
        name="lookahead",
        passed=False,
        detail=detail,
        metric={"violations": violations},
        remediation="Remove the violations: input_offset must be ≥0; do not use current-bar close before bar closes; remove future_* params.",
    )
