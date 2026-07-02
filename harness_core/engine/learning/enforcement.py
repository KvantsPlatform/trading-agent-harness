"""Operational enforcement for Phase 4 learning-loop decisions."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from harness_core.models import BrainEvent, LearningSnapshot, StrategyDeployment


ACTIVE_DEPLOYMENT_STATUSES = ("paper_active", "live_starting", "live_running", "paused")


def enforcement_from_report(report: dict[str, Any]) -> dict[str, Any]:
    recommendations = report.get("recommendation") or []
    if isinstance(recommendations, str):
        recommendations = [recommendations]
    primary = recommendations[0] if recommendations else "collect_more_telemetry"
    status = report.get("overall_status", "INSUFFICIENT_DATA")
    entries_blocked = status == "FAIL"
    return {
        "learning_status": status,
        "learning_recommendation": primary,
        "enforced_action": "block_new_entries" if entries_blocked else "allow_new_entries",
        "entries_blocked": entries_blocked,
        "recommendations": recommendations,
    }


def enforcement_from_snapshot(snapshot: LearningSnapshot) -> dict[str, Any]:
    report = snapshot.report()
    enforcement = enforcement_from_report(report)
    enforcement["learning_status"] = snapshot.status
    enforcement["learning_recommendation"] = snapshot.recommendation
    if snapshot.status == "FAIL" or bool(snapshot.entries_blocked):
        enforcement["enforced_action"] = snapshot.enforced_action
        if enforcement["enforced_action"] == "allow_new_entries":
            enforcement["enforced_action"] = "block_new_entries"
        enforcement["entries_blocked"] = True
    return enforcement


def latest_learning_snapshot(db: Session, strategy_id: int) -> LearningSnapshot | None:
    return (
        db.query(LearningSnapshot)
        .filter(LearningSnapshot.strategy_id == strategy_id)
        .order_by(LearningSnapshot.snapshot_at.desc(), LearningSnapshot.id.desc())
        .first()
    )


def learning_hard_block_reason(db: Session, strategy_id: int) -> str | None:
    snapshot = latest_learning_snapshot(db, strategy_id)
    if snapshot is None:
        return None
    enforcement = enforcement_from_snapshot(snapshot)
    if not bool(enforcement["entries_blocked"]):
        return None
    return (
        "Learning hard block: latest snapshot "
        f"{snapshot.status} recommends {snapshot.recommendation}; "
        "new entries are blocked until a non-blocking learning snapshot clears it."
    )


def apply_learning_enforcement(
    *,
    db: Session,
    strategy_id: int,
    enforcement: dict[str, Any],
    initiated_by: str = "system",
) -> list[str]:
    rows = (
        db.query(StrategyDeployment)
        .filter(
            StrategyDeployment.strategy_id == strategy_id,
            StrategyDeployment.status.in_(ACTIVE_DEPLOYMENT_STATUSES),
        )
        .order_by(StrategyDeployment.deployed_at.desc(), StrategyDeployment.id.desc())
        .all()
    )
    deployment_ids: list[str] = []
    for deployment in rows:
        if (
            deployment.learning_status == enforcement["learning_status"]
            and deployment.learning_recommendation == enforcement["learning_recommendation"]
            and bool(deployment.entries_blocked) == bool(enforcement["entries_blocked"])
        ):
            continue
        deployment.learning_status = enforcement["learning_status"]
        deployment.learning_recommendation = enforcement["learning_recommendation"]
        deployment.entries_blocked = bool(enforcement["entries_blocked"])
        deployment_ids.append(deployment.deployment_id)

    if not deployment_ids:
        return deployment_ids

    event = BrainEvent(
        strategy_id=strategy_id,
        timestamp=datetime.now(timezone.utc),
        kind="learning_enforcement",
        title=(
            "Learning enforcement: "
            f"{enforcement['enforced_action']} -> {enforcement['learning_recommendation']}"
        ),
        body=json.dumps(enforcement.get("recommendations") or [], default=str),
        data_json=json.dumps(
            {
                "initiated_by": initiated_by,
                "deployments_updated": deployment_ids,
                **enforcement,
            },
            default=str,
        ),
    )
    db.add(event)
    return deployment_ids
