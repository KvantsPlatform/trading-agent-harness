"""Orchestrator: combine telemetry + backtest telemetry into a learning report."""
from __future__ import annotations
from typing import Any

from harness_core.engine.learning.costs import check_cost_calibration, fallback_modeled_cost_bps
from harness_core.engine.learning.decay import check_edge_decay
from harness_core.engine.learning.drift import attribute_drift, check_drift


_STATUS_PRIORITY = {"FAIL": 3, "WARNING": 2, "PASS": 1, "INSUFFICIENT_DATA": 0}


def _cascade_status(statuses: list[str]) -> str:
    """Worst status wins, but PASS beats INSUFFICIENT_DATA if any check has data."""
    real_statuses = [s for s in statuses if s != "INSUFFICIENT_DATA"]
    if not real_statuses:
        return "INSUFFICIENT_DATA"
    return max(real_statuses, key=lambda s: _STATUS_PRIORITY[s])


def _recommend(
    overall: str, *, drift: dict[str, Any], cost: dict[str, Any], decay: dict[str, Any],
) -> list[str]:
    """Return ordered list of recommended actions. First action is primary."""
    if overall == "FAIL":
        actions: list[str] = []
        if decay.get("status") == "FAIL":
            actions.append("pause_or_reduce")
            actions.append("reoptimize")
        elif drift.get("status") == "FAIL":
            actions.append("investigate_drift")
            actions.append("reoptimize")
        elif cost.get("status") == "FAIL":
            actions.append("recalibrate_costs")
        else:
            actions.append("investigate_failure")
        return actions
    if overall == "WARNING":
        return ["monitor"]
    if overall == "PASS":
        return ["hold"]
    return ["collect_more_telemetry"]


def build_learning_report(
    *,
    telemetry: dict[str, Any],
    backtest_telemetry: dict[str, Any] | None = None,
    venue: str | None = None,
    notional_usd: float = 10_000.0,
    runtime_rolling_sharpes: list[float] | None = None,
    backtest_rolling_sharpes_distribution: list[float] | None = None,
) -> dict[str, Any]:
    """Build the full learning report by orchestrating the three sub-checks
    plus drift attribution. Falls back to venue catalog when backtest telemetry
    is missing. Adds 'reoptimize' to recommendations when decay or drift FAIL.
    """
    # Resolve modeled cost
    modeled_cost_bps: float | None = None
    modeled_slippage_bps: float | None = None
    if backtest_telemetry:
        modeled_cost_bps = backtest_telemetry.get("modeled_cost_bps")
        modeled_slippage_bps = backtest_telemetry.get("modeled_slippage_bps")
    if modeled_cost_bps is None and venue:
        # Fall back to broker_venue_catalog
        modeled_cost_bps = fallback_modeled_cost_bps(venue=venue, notional_usd=notional_usd)

    # Resolve backtest return
    backtest_return_pct = backtest_telemetry.get("return_pct") if backtest_telemetry else None

    # Run three checks
    drift = check_drift(
        runtime_return_pct=telemetry.get("runtime_return_pct"),
        backtest_return_pct=backtest_return_pct,
        runtime_rolling_sharpes=runtime_rolling_sharpes,
        backtest_rolling_sharpes_distribution=backtest_rolling_sharpes_distribution,
    )

    cost = check_cost_calibration(
        realized_fee_bps=telemetry.get("realized_fee_bps"),
        modeled_cost_bps=modeled_cost_bps,
        realized_slippage_bps=telemetry.get("realized_slippage_bps"),
        modeled_slippage_bps=modeled_slippage_bps,
    )

    closed_trades = telemetry.get("closed_trades") or []
    has_regime_tags = any(t.get("regime") for t in closed_trades)
    if has_regime_tags:
        decay = check_edge_decay(closed_trades=closed_trades)
    else:
        closed_pnls = [t.get("pnl", 0) for t in closed_trades]
        decay = check_edge_decay(closed_pnls=closed_pnls)

    overall = _cascade_status([drift["status"], cost["status"], decay["status"]])
    recommendation = _recommend(overall, drift=drift, cost=cost, decay=decay)

    # Drift attribution
    attribution: dict[str, Any] = {}
    if (telemetry.get("runtime_return_pct") is not None
            and backtest_return_pct is not None and backtest_return_pct != 0):
        attribution = attribute_drift(
            runtime_return_pct=telemetry["runtime_return_pct"],
            backtest_return_pct=backtest_return_pct,
            realized_fee_bps=telemetry.get("realized_fee_bps"),
            modeled_cost_bps=modeled_cost_bps,
            realized_slippage_bps=telemetry.get("realized_slippage_bps"),
            modeled_slippage_bps=modeled_slippage_bps,
            n_trades=int(telemetry.get("fills_count", 0)),
        )

    return {
        "strategy_id": telemetry.get("strategy_id"),
        "overall_status": overall,
        "recommendation": recommendation,
        "runtime": telemetry,
        "backtest_available": backtest_telemetry is not None,
        "drift": drift,
        "cost_calibration": cost,
        "edge_decay": decay,
        "drift_attribution": attribution,
    }
