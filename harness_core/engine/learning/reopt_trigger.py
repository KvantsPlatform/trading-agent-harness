"""Closed-loop reoptimization service for Phase 4 learning reports."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
from typing import Any

from sqlalchemy.orm import Session

from harness_core.compiler.compiler import compile_graph
from harness_core.engine.learning.artifacts import baseline_for_strategy, create_research_artifact
from harness_core.engine.sweep import SweepConfig, persist_sweep, run_sweep
from harness_core.engine.walk_forward import (
    WalkForwardConfig,
    param_stability_matrix,
    persist_walk_forward,
    run_walk_forward,
)
from harness_core.models import BrainEvent, LearningReoptimizationRun, Strategy
from harness_core.strategies.graph_hash import graph_fingerprint


@dataclass
class ReoptResult:
    run_id: int
    status: str
    reason: str
    initiated_by: str
    submitted_at: str
    completed_at: str | None
    sweep_run_id: str | None
    walk_forward_run_id: str | None
    champion_artifact_id: int | None
    candidate_artifact_id: int | None
    result: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "reason": self.reason,
            "initiated_by": self.initiated_by,
            "submitted_at": self.submitted_at,
            "completed_at": self.completed_at,
            "sweep_run_id": self.sweep_run_id,
            "walk_forward_run_id": self.walk_forward_run_id,
            "champion_artifact_id": self.champion_artifact_id,
            "candidate_artifact_id": self.candidate_artifact_id,
            "result": self.result,
        }


def _default_dates() -> tuple[date, date]:
    end = date.today()
    start = end - timedelta(days=180)
    return start, end


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _accepted_params_from_walk_forward(stability: dict[str, dict], folds: list[Any]) -> dict[str, Any]:
    stable_params = {
        key: stats.get("mean")
        for key, stats in (stability or {}).items()
        if isinstance(stats, dict) and stats.get("mean") is not None
    }
    if stable_params:
        return stable_params
    if not folds:
        return {}
    return dict(folds[-1].best_params or {})


def _serialize_fold(fold: Any) -> dict[str, Any]:
    return {
        "fold": fold.fold,
        "train_start": str(fold.train_start),
        "train_end": str(fold.train_end),
        "test_start": str(fold.test_start),
        "test_end": str(fold.test_end),
        "best_params": fold.best_params,
        "is_sharpe": fold.is_sharpe,
        "oos_sharpe": fold.oos_sharpe,
        "oos_trades": fold.oos_trades,
        "oos_total_return": fold.oos_total_return,
        "oos_max_dd": fold.oos_max_dd,
    }


def _run_to_result(run: LearningReoptimizationRun) -> ReoptResult:
    return ReoptResult(
        run_id=run.id,
        status=run.status,
        reason=run.reason,
        initiated_by=run.initiated_by,
        submitted_at=run.submitted_at.isoformat(),
        completed_at=run.completed_at.isoformat() if run.completed_at else None,
        sweep_run_id=run.sweep_run_id,
        walk_forward_run_id=run.walk_forward_run_id,
        champion_artifact_id=run.champion_artifact_id,
        candidate_artifact_id=run.candidate_artifact_id,
        result=run.result(),
    )


def _record_reoptimization_event(
    *,
    db_session: Session,
    strategy_id: int,
    run: LearningReoptimizationRun,
    reason: str,
    initiated_by: str,
    title_status: str,
    body: str,
    extra: dict[str, Any] | None = None,
) -> None:
    data = {
        "run_id": run.id,
        "sweep_run_id": run.sweep_run_id,
        "walk_forward_run_id": run.walk_forward_run_id,
        "champion_artifact_id": run.champion_artifact_id,
        "candidate_artifact_id": run.candidate_artifact_id,
        "reason": reason,
        "initiated_by": initiated_by,
    }
    if extra:
        data.update(extra)
    db_session.add(
        BrainEvent(
            strategy_id=strategy_id,
            timestamp=datetime.now(timezone.utc),
            kind="reoptimization_triggered",
            title=f"Reoptimization {title_status}: {reason}",
            body=body,
            data_json=json.dumps(data, default=str),
        )
    )


def trigger_reoptimization(
    *,
    db_session: Session,
    strategy: Strategy,
    reason: str,
    initiated_by: str,
    sweep_budget: int = 16,
    wf_folds: int = 3,
    trials_per_fold: int = 8,
    start_date: date | None = None,
    end_date: date | None = None,
) -> ReoptResult:
    """Run bounded sweep + walk-forward and persist a candidate artifact.

    This deliberately does not mutate the live strategy graph. It records a
    challenger artifact and a run row; promotion stays a separate operator or
    agent decision.
    """
    initiated_by = (initiated_by or "user")[:120]
    reason = (reason or "user-request")[:120]
    if start_date is None or end_date is None:
        default_start, default_end = _default_dates()
        start_date = start_date or default_start
        end_date = end_date or default_end

    champion, _baseline = baseline_for_strategy(db_session, strategy.id)
    result_payload: dict[str, Any] = {
        "config": {
            "sweep_budget": sweep_budget,
            "wf_folds": wf_folds,
            "trials_per_fold": trials_per_fold,
            "start_date": str(start_date),
            "end_date": str(end_date),
            "objective": "sharpe",
        }
    }
    run = LearningReoptimizationRun(
        strategy_id=strategy.id,
        reason=reason,
        status="running",
        champion_artifact_id=champion.id if champion else None,
        initiated_by=initiated_by,
        result_json=json.dumps(result_payload, default=str),
    )
    db_session.add(run)
    db_session.commit()
    db_session.refresh(run)

    try:
        graph = strategy.graph()
        if "schema_version" not in graph:
            graph["schema_version"] = "1.0.0"
        graph_hash = graph_fingerprint(graph)
        compiled = compile_graph(graph, strategy_id=str(strategy.id))

        sweep_cfg = SweepConfig(
            strategy_id=str(strategy.id),
            budget=sweep_budget,
            start=start_date,
            end=end_date,
            objective="sharpe",
        )
        sweep = run_sweep(compiled, sweep_cfg)
        persist_sweep(sweep)
        run.sweep_run_id = sweep.run_id
        db_session.commit()

        wf_cfg = WalkForwardConfig(
            strategy_id=str(strategy.id),
            folds=wf_folds,
            trials_per_fold=trials_per_fold,
            start=start_date,
            end=end_date,
            objective="sharpe",
        )
        walk_forward = run_walk_forward(compiled, wf_cfg)
        stability = param_stability_matrix(walk_forward)
        persist_walk_forward(walk_forward, stability)

        oos_returns = [
            float(f.oos_total_return)
            for f in walk_forward.folds
            if f.oos_total_return is not None
        ]
        rolling_sharpes = [float(f.oos_sharpe) for f in walk_forward.folds]
        candidate = create_research_artifact(
            db=db_session,
            strategy_id=strategy.id,
            graph_hash=graph_hash,
            source="learning_reoptimization",
            walk_forward_run_id=walk_forward.run_id,
            expected_return_pct=_mean(oos_returns),
            rolling_sharpes=rolling_sharpes,
            accepted_params=_accepted_params_from_walk_forward(stability, walk_forward.folds),
            regime_assumptions={
                "reason": reason,
                "champion_artifact_id": champion.id if champion else None,
                "sweep_run_id": sweep.run_id,
            },
            created_by=initiated_by,
            status="candidate",
        )

        result_payload.update({
            "sweep": {
                "run_id": sweep.run_id,
                "n_trials_completed": sweep.n_trials_completed,
                "best_params": sweep.best_params,
                "best_objective": sweep.best_objective,
                "failed_trials": sweep.failed_trials,
            },
            "walk_forward": {
                "run_id": walk_forward.run_id,
                "wfe_score": walk_forward.wfe_score,
                "duration_s": walk_forward.duration_s,
                "folds": [_serialize_fold(f) for f in walk_forward.folds],
                "param_stability": stability,
            },
        })
        completed_at = datetime.now(timezone.utc)
        run.status = "completed"
        run.walk_forward_run_id = walk_forward.run_id
        run.candidate_artifact_id = candidate.id
        run.result_json = json.dumps(result_payload, default=str)
        run.completed_at = completed_at.replace(tzinfo=None)
        _record_reoptimization_event(
            db_session=db_session,
            strategy_id=strategy.id,
            run=run,
            reason=reason,
            initiated_by=initiated_by,
            title_status="completed",
            body=(
                f"Initiated by {initiated_by}. Candidate artifact "
                f"{candidate.id} from walk-forward {walk_forward.run_id}."
            ),
        )
        db_session.commit()
        db_session.refresh(run)
        return _run_to_result(run)
    except Exception as exc:
        db_session.rollback()
        run = db_session.get(LearningReoptimizationRun, run.id)
        if run is not None:
            payload = run.result()
            payload["error"] = {"type": exc.__class__.__name__, "message": str(exc)}
            run.status = "failed"
            run.result_json = json.dumps(payload, default=str)
            run.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            _record_reoptimization_event(
                db_session=db_session,
                strategy_id=strategy.id,
                run=run,
                reason=reason,
                initiated_by=initiated_by,
                title_status="failed",
                body=f"Reoptimization failed: {exc}",
                extra={"error": payload["error"]},
            )
            db_session.commit()
        raise
