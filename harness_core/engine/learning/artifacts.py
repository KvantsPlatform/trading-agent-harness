from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from harness_core.models import StrategyDeployment, StrategyResearchArtifact


def create_research_artifact(
    *,
    db: Session,
    strategy_id: int,
    graph_hash: str,
    source: str,
    hypothesis_id: int | None = None,
    backtest_run_id: str | None = None,
    walk_forward_run_id: str | None = None,
    modeled_cost_bps: float | None = None,
    modeled_slippage_bps: float | None = None,
    expected_return_pct: float | None = None,
    rolling_sharpes: list[float] | None = None,
    accepted_params: dict[str, Any] | None = None,
    regime_assumptions: dict[str, Any] | None = None,
    created_by: str = "system",
    status: str = "accepted",
) -> StrategyResearchArtifact:
    artifact = StrategyResearchArtifact(
        strategy_id=strategy_id,
        graph_hash=graph_hash,
        source=source,
        hypothesis_id=hypothesis_id,
        backtest_run_id=backtest_run_id,
        walk_forward_run_id=walk_forward_run_id,
        modeled_cost_bps=modeled_cost_bps,
        modeled_slippage_bps=modeled_slippage_bps,
        expected_return_pct=expected_return_pct,
        rolling_sharpes_json=json.dumps(rolling_sharpes or []),
        accepted_params_json=json.dumps(accepted_params or {}),
        regime_assumptions_json=json.dumps(regime_assumptions or {}),
        status=status,
        created_by=created_by,
    )
    db.add(artifact)
    db.commit()
    db.refresh(artifact)
    return artifact


def latest_research_artifact(db: Session, strategy_id: int) -> StrategyResearchArtifact | None:
    return (
        db.query(StrategyResearchArtifact)
        .filter(
            StrategyResearchArtifact.strategy_id == strategy_id,
            StrategyResearchArtifact.status == "accepted",
        )
        .order_by(
            StrategyResearchArtifact.created_at.desc(),
            StrategyResearchArtifact.id.desc(),
        )
        .first()
    )


def latest_research_artifact_for_graph(
    db: Session,
    strategy_id: int,
    graph_hash: str,
) -> StrategyResearchArtifact | None:
    return (
        db.query(StrategyResearchArtifact)
        .filter(
            StrategyResearchArtifact.strategy_id == strategy_id,
            StrategyResearchArtifact.status == "accepted",
            StrategyResearchArtifact.graph_hash == graph_hash,
        )
        .order_by(
            StrategyResearchArtifact.created_at.desc(),
            StrategyResearchArtifact.id.desc(),
        )
        .first()
    )


def baseline_for_strategy(
    db: Session,
    strategy_id: int,
) -> tuple[StrategyResearchArtifact | None, dict[str, Any] | None]:
    deployment = (
        db.query(StrategyDeployment)
        .filter(StrategyDeployment.strategy_id == strategy_id)
        .order_by(
            StrategyDeployment.deployed_at.desc(),
            StrategyDeployment.id.desc(),
        )
        .first()
    )

    artifact: StrategyResearchArtifact | None = None
    if deployment is not None and deployment.research_artifact_id is not None:
        artifact = db.get(StrategyResearchArtifact, deployment.research_artifact_id)
        if (
            artifact is None
            or artifact.strategy_id != strategy_id
            or artifact.status != "accepted"
            or (
                deployment.graph_hash is not None
                and artifact.graph_hash != deployment.graph_hash
            )
        ):
            artifact = None

    if artifact is None and deployment is not None and deployment.graph_hash is not None:
        artifact = latest_research_artifact_for_graph(
            db,
            strategy_id,
            deployment.graph_hash,
        )

    if deployment is not None and deployment.graph_hash is not None:
        return artifact, artifact_to_backtest_telemetry(artifact)

    if artifact is None:
        artifact = latest_research_artifact(db, strategy_id)

    return artifact, artifact_to_backtest_telemetry(artifact)


def artifact_to_backtest_telemetry(
    artifact: StrategyResearchArtifact | None,
) -> dict[str, Any] | None:
    if artifact is None:
        return None
    return {
        "return_pct": artifact.expected_return_pct,
        "modeled_cost_bps": artifact.modeled_cost_bps,
        "modeled_slippage_bps": artifact.modeled_slippage_bps,
        "rolling_sharpes": artifact.rolling_sharpes(),
        "accepted_params": artifact.accepted_params(),
        "regime_assumptions": artifact.regime_assumptions(),
        "artifact_id": artifact.id,
        "graph_hash": artifact.graph_hash,
    }
