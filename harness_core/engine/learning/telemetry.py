"""Telemetry aggregation: collects runtime fills + equity into a normalized report."""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any

from harness_core.engine.learning.costs import compute_realized_slippage_bps


@dataclass
class TelemetryReport:
    strategy_id: int
    deployment_count: int = 0
    fills_count: int = 0
    equity_points_count: int = 0
    latest_equity: float | None = None
    start_equity: float | None = None
    runtime_return_pct: float | None = None
    realized_pnl_usd: float = 0.0
    total_notional_usd: float = 0.0
    total_fees_usd: float = 0.0
    realized_fee_bps: float | None = None
    realized_slippage_bps: float | None = None
    closed_trades: list[dict[str, Any]] = field(default_factory=list)
    deployments: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "deployment_count": self.deployment_count,
            "fills_count": self.fills_count,
            "equity_points_count": self.equity_points_count,
            "latest_equity": self.latest_equity,
            "start_equity": self.start_equity,
            "runtime_return_pct": self.runtime_return_pct,
            "realized_pnl_usd": self.realized_pnl_usd,
            "total_notional_usd": self.total_notional_usd,
            "total_fees_usd": self.total_fees_usd,
            "realized_fee_bps": self.realized_fee_bps,
            "realized_slippage_bps": self.realized_slippage_bps,
            "closed_trades": self.closed_trades,
            "deployments": self.deployments,
        }


def build_strategy_telemetry(
    *,
    strategy_id: int,
    deployments: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    equity_points: list[dict[str, Any]],
) -> TelemetryReport:
    """Aggregate runtime telemetry into a normalized report.

    Inputs are dicts (callers materialize from RuntimeFill / RuntimeEquityPoint /
    StrategyDeployment ORM rows). Keeps the aggregation logic pure for testing.
    """
    report = TelemetryReport(strategy_id=strategy_id)
    report.deployments = list(deployments)
    report.deployment_count = len(deployments)
    report.fills_count = len(fills)
    report.equity_points_count = len(equity_points)

    if fills:
        report.total_notional_usd = float(sum(f.get("notional", 0) for f in fills))
        report.total_fees_usd = float(sum(f.get("fee_usd", 0) for f in fills))
        if report.total_notional_usd > 0:
            report.realized_fee_bps = report.total_fees_usd / report.total_notional_usd * 10_000
        report.realized_slippage_bps = compute_realized_slippage_bps(fills)

        # Closed trades extracted (carry pnl + regime + timestamp through)
        report.closed_trades = [
            {
                "pnl": float(f.get("pnl", 0)),
                "regime": f.get("regime"),
                "ts": f.get("ts"),
            }
            for f in fills if f.get("is_close")
        ]
        report.realized_pnl_usd = float(sum(t["pnl"] for t in report.closed_trades))

    if equity_points:
        sorted_eq = sorted(equity_points, key=lambda p: p.get("ts", ""))
        if any(p.get("deployment_id") for p in sorted_eq):
            by_deployment: dict[str, list[dict[str, Any]]] = {}
            for point in sorted_eq:
                deployment_id = point.get("deployment_id")
                if not deployment_id:
                    continue
                by_deployment.setdefault(str(deployment_id), []).append(point)
            starts = [points[0] for points in by_deployment.values() if points]
            latest = [points[-1] for points in by_deployment.values() if points]
            report.start_equity = float(sum(p.get("equity", 0) for p in starts))
            report.latest_equity = float(sum(p.get("equity", 0) for p in latest))
        else:
            report.start_equity = float(sorted_eq[0].get("equity", 0))
            report.latest_equity = float(sorted_eq[-1].get("equity", 0))
        if report.start_equity > 0:
            report.runtime_return_pct = (
                (report.latest_equity - report.start_equity) / report.start_equity * 100.0
            )

    return report
