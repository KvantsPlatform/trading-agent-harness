"""gate_all: runs all six gates and emits a GateReport."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from harness_core.engine.gates.base import GateReport, GateResult
from harness_core.engine.gates.costs import gate_costs
from harness_core.engine.gates.leverage import gate_leverage
from harness_core.engine.gates.lookahead import gate_lookahead
from harness_core.engine.gates.oos_gap import gate_oos_gap
from harness_core.engine.gates.sample_size import gate_sample_size
from harness_core.engine.gates.significance import gate_significance
from harness_core.engine.walkforward.report import WalkForwardReport


def gate_all(
    *,
    graph: dict[str, Any],
    wfr: WalkForwardReport,
    strategy_id: str,
    cost_per_trade_bps: float = 10.0,
    min_trades: int = 20,
    min_cost_ratio: float = 3.0,
    max_oos_gap: float = 0.5,
    leverage_cap: float = 100.0,
    min_t_stat: float = 2.0,
) -> GateReport:
    results: list[GateResult] = [
        gate_sample_size(wfr, min_trades=min_trades),
        gate_costs(wfr, cost_per_trade_bps=cost_per_trade_bps, min_ratio=min_cost_ratio),
        gate_oos_gap(wfr, max_sharpe_gap=max_oos_gap),
        gate_lookahead(graph),
        gate_leverage(graph, wfr, cap=leverage_cap),
        gate_significance(wfr, min_t_stat=min_t_stat),
    ]
    return GateReport(results=results, timestamp=datetime.now(timezone.utc), strategy_id=strategy_id)


def write_gate_report(report: GateReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.to_markdown(), encoding="utf-8")
