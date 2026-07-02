"""gate_costs: gross edge per trade must exceed round-trip cost by min_ratio."""
from __future__ import annotations

from harness_core.engine.gates.base import GateResult
from harness_core.engine.walkforward.report import WalkForwardReport


def gate_costs(
    wfr: WalkForwardReport,
    cost_per_trade_bps: float = 10.0,
    min_ratio: float = 3.0,
) -> GateResult:
    returns = wfr.total_oos_returns
    n_trades = wfr.total_oos_trades
    if not returns or n_trades == 0:
        return GateResult(
            name="costs",
            passed=False,
            detail="No OOS trades — cannot compute edge/cost ratio.",
            metric={},
            remediation="Strategy produces no trades over the OOS windows.",
        )
    total_return_bps = sum(returns) * 10_000
    avg_trade_bps = total_return_bps / n_trades if n_trades else 0
    ratio = avg_trade_bps / cost_per_trade_bps if cost_per_trade_bps > 0 else 0
    passed = ratio >= min_ratio
    return GateResult(
        name="costs",
        passed=passed,
        detail=f"Edge/cost ratio {ratio:.2f}× (avg trade {avg_trade_bps:.1f} bps vs cost {cost_per_trade_bps:.1f} bps; target ≥{min_ratio:.1f}×)",
        metric={"avg_trade_bps": avg_trade_bps, "cost_per_trade_bps": cost_per_trade_bps, "ratio": ratio, "min_ratio": min_ratio},
        remediation=None if passed else "Raise entry threshold to filter to higher-conviction signals, or lower cost (use maker fills, hold longer to amortize).",
    )
