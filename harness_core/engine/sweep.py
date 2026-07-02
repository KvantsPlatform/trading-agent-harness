from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal


@dataclass
class Trial:
    number: int
    params: dict
    objective: float
    state: str = "complete"


@dataclass
class SweepConfig:
    strategy_id: str
    budget: int
    start: date
    end: date
    objective: Literal["sharpe", "sortino", "cagr"] = "sharpe"
    initial_capital: float = 10_000.0
    fee_rate_taker: float = 0.0005
    slippage_bps: float = 5


@dataclass
class SweepResult:
    run_id: str
    strategy_id: str
    n_trials_completed: int
    best_params: dict
    best_objective: float
    trials: list[Trial] = field(default_factory=list)
    duration_s: float = 0.0
    failed_trials: int = 0


def discover_tunable_params(
    *,
    indicators: list[dict] | None = None,
    conditions: list[dict] | None = None,
    signals: list[dict] | None = None,
    sizing: list[dict] | None = None,
    risk: list[dict] | None = None,
    customs: list[dict] | None = None,
) -> dict[str, dict]:
    """Walk every node category, return {<node_id>.<param>: {min, max, step, label, default}}.

    Sweep metadata can arrive in two shapes:
    1. Standard nodes: separate `sweep_metadata` dict on the IR entry
    2. Pine-custom nodes: nested {value, min, max, step, label} in params
    """
    out: dict[str, dict] = {}

    def _walk_standard(entries: list[dict] | None) -> None:
        for e in entries or []:
            nid = e.get("id")
            if not nid:
                continue
            sweep_meta = e.get("sweep_metadata") or {}
            params = e.get("params") or {}
            for pname, meta in sweep_meta.items():
                if not isinstance(meta, dict):
                    continue
                if "min" not in meta or "max" not in meta:
                    continue
                out[f"{nid}.{pname}"] = {
                    "default": params.get(pname),
                    **{k: meta[k] for k in ("min", "max", "step", "label") if k in meta},
                }

    for entries in (indicators, conditions, signals, sizing, risk):
        _walk_standard(entries)
    # Customs: sweep meta is nested in params
    for c in customs or []:
        nid = c.get("node_id")
        if not nid:
            continue
        for pname, raw in (c.get("params") or {}).items():
            if isinstance(raw, dict) and "value" in raw and "min" in raw and "max" in raw:
                out[f"{nid}.{pname}"] = {
                    "default": raw["value"],
                    **{k: raw[k] for k in ("min", "max", "step", "label") if k in raw},
                }
    return out


# Map sweep-objective labels (user-facing) to the actual metric keys
# emitted by `run_backtest`. Plan spec uses short labels (sharpe / sortino /
# cagr); engine uses suffixed keys (sharpe_ratio / sortino_ratio /
# total_return_pct). Keep this in one place so future objectives stay
# consistent.
_OBJECTIVE_METRIC_MAP = {
    "sharpe": "sharpe_ratio",
    "sortino": "sortino_ratio",
    "cagr": "total_return_pct",  # approximate — we don't compute true CAGR yet
}


def apply_trial_params(compiled, trial_params: dict):
    """Return a deep-clone with trial params substituted in place."""
    from copy import deepcopy

    clone = deepcopy(compiled)
    by_nid: dict[str, tuple[str, dict]] = {}
    for cat in ("indicators", "conditions", "signals", "sizing", "risk"):
        for e in getattr(clone, cat, []):
            if e.get("id"):
                by_nid[e["id"]] = ("standard", e)
    for c in getattr(clone, "customs", []):
        nid = c.get("node_id")
        if nid:
            by_nid[nid] = ("custom", c)
    for key, value in trial_params.items():
        nid, _, pname = key.partition(".")
        target = by_nid.get(nid)
        if target is None:
            continue
        kind, entry = target
        params = entry.get("params") or {}
        if kind == "standard":
            params[pname] = value
        else:  # custom: preserve metadata, replace inner value
            raw = params.get(pname)
            if isinstance(raw, dict) and "value" in raw:
                raw["value"] = value
            else:
                params[pname] = value
        entry["params"] = params
    return clone


def sweep_objective(
    compiled,
    tunable: dict,
    objective_metric: str,
    start,
    end,
    initial_capital: float = 10_000,
):
    """Return an Optuna-compatible objective: (trial) -> float.

    Maps the user-facing objective_metric label ("sharpe", "sortino", "cagr")
    to the actual metric key the engine emits ("sharpe_ratio", etc.). If the
    backtest produces no trades (or the metric is missing), returns 0.0 so
    Optuna doesn't crash.
    """
    from harness_core.engine.backtest import run_backtest

    metric_key = _OBJECTIVE_METRIC_MAP.get(objective_metric, objective_metric)

    def _objective(trial) -> float:
        params: dict = {}
        for key, meta in tunable.items():
            min_v, max_v = meta["min"], meta["max"]
            step = meta.get("step")
            if isinstance(min_v, int) and isinstance(max_v, int):
                params[key] = trial.suggest_int(key, min_v, max_v, step=step or 1)
            else:
                params[key] = trial.suggest_float(key, float(min_v), float(max_v), step=step)
        clone = apply_trial_params(compiled, params)
        result = run_backtest(
            clone,
            start_date=str(start),
            end_date=str(end),
            initial_capital=initial_capital,
        )
        metrics = result.metrics or {}
        value = metrics.get(metric_key)
        if value is None or not isinstance(value, (int, float)):
            return 0.0
        return float(value)

    return _objective


def run_sweep(compiled, config: SweepConfig) -> SweepResult:
    """Run a Bayesian hyper-parameter sweep over the compiled strategy.

    Uses Optuna's TPESampler (Bayesian) + MedianPruner for early stopping.
    Returns a SweepResult with best params + every trial captured.
    """
    import time
    import uuid

    import optuna

    run_id = f"sw_{uuid.uuid4().hex[:8]}"
    tunable = discover_tunable_params(
        indicators=getattr(compiled, "indicators", None),
        conditions=getattr(compiled, "conditions", None),
        signals=getattr(compiled, "signals", None),
        sizing=getattr(compiled, "sizing", None),
        risk=getattr(compiled, "risk", None),
        customs=getattr(compiled, "customs", None),
    )
    objective = sweep_objective(
        compiled,
        tunable,
        config.objective,
        config.start,
        config.end,
        config.initial_capital,
    )
    # Silence Optuna's per-trial INFO logs during pytest runs.
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    study = optuna.create_study(
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=42),
        pruner=optuna.pruners.MedianPruner(),
    )
    t0 = time.time()
    study.optimize(objective, n_trials=config.budget, show_progress_bar=False)
    duration = time.time() - t0
    trials = [
        Trial(
            number=t.number,
            params=dict(t.params),
            objective=float(t.value) if t.value is not None else float("nan"),
            state=t.state.name,
        )
        for t in study.trials
    ]
    failed = sum(1 for t in study.trials if t.state.name != "COMPLETE")
    return SweepResult(
        run_id=run_id,
        strategy_id=config.strategy_id,
        n_trials_completed=len(study.trials) - failed,
        best_params=dict(study.best_params) if study.best_trial else {},
        best_objective=float(study.best_value) if study.best_trial else float("nan"),
        trials=trials,
        duration_s=duration,
        failed_trials=failed,
    )


def persist_sweep(result: SweepResult, root: Path | str = "data/sweeps") -> Path:
    """Persist a SweepResult to disk: result.json + trials.parquet.

    Layout: {root}/{strategy_id}/{run_id}/result.json + trials.parquet.
    Returns the directory path so the caller can surface it to the user.
    """
    import json

    import pandas as pd

    out = Path(root) / result.strategy_id / result.run_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(
        json.dumps(
            {
                "run_id": result.run_id,
                "strategy_id": result.strategy_id,
                "n_trials_completed": result.n_trials_completed,
                "best_params": result.best_params,
                "best_objective": result.best_objective,
                "duration_s": result.duration_s,
                "failed_trials": result.failed_trials,
            },
            indent=2,
        )
    )
    if result.trials:
        df = pd.DataFrame(
            [
                {"trial": t.number, "objective": t.objective, "state": t.state, **t.params}
                for t in result.trials
            ]
        )
        df.to_parquet(out / "trials.parquet", index=False)
    return out


# ── Req 7 Phase 4: point the Optuna sweep at the FORMULA engine ──────────────
# Instead of tuning graph-node params (run_sweep above), search over a formula
# TEMPLATE's integer parameters — e.g. the lookback `n` in
# "-rank(ts_mean(returns(close,1), {lookback}))". Each trial fills the
# {placeholders}, evaluates the concrete expression through the (Numba-
# accelerated) formula engine, and reads the objective metric. This is the
# "formula alphas become the search target" half of Phase 4; it reuses the same
# SweepResult/Trial structures so downstream persistence/UX is unchanged.
def run_formula_sweep(
    template: str,
    param_space: dict[str, tuple[int, int, int]],
    formula_config: dict,
    config: SweepConfig,
) -> SweepResult:
    """Optuna sweep over a formula template's integer params via evaluate_formula.

    Args:
      template:      a formula expression with ``{name}`` placeholders, one per
                     entry in ``param_space`` (Python str.format style).
      param_space:   ``{name: (min, max, step)}`` integer search ranges.
      formula_config: passed straight to ``evaluate_formula`` (mode / timeframe /
                     exchange / symbols|universe / rebalance_bars / …).
      config:        SweepConfig (budget, start, end, objective, capital).

    A trial whose expression errors, has no data, or yields a NaN objective is
    pruned (counts as failed, never poisons the search). Returns a SweepResult.
    """
    import math
    import time
    import uuid

    import optuna

    from harness_core.engine.formula import evaluate_formula

    metric_key = _OBJECTIVE_METRIC_MAP.get(config.objective, config.objective)
    run_id = f"fsw_{uuid.uuid4().hex[:8]}"

    def _objective(trial) -> float:
        params: dict[str, int] = {}
        for name, (lo, hi, step) in param_space.items():
            params[name] = trial.suggest_int(name, int(lo), int(hi), step=int(step or 1))
        try:
            expr = template.format(**params)
        except (KeyError, IndexError) as e:
            raise optuna.TrialPruned() from e
        res = evaluate_formula(
            expr,
            formula_config,
            start_date=config.start.isoformat(),
            end_date=config.end.isoformat(),
            initial_capital=config.initial_capital,
        )
        if getattr(res, "status", "") != "ok":
            raise optuna.TrialPruned()
        val = (getattr(res, "metrics", None) or {}).get(metric_key)
        if val is None or (isinstance(val, float) and math.isnan(val)):
            raise optuna.TrialPruned()
        return float(val)

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    study = optuna.create_study(
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=42),
        pruner=optuna.pruners.MedianPruner(),
    )
    t0 = time.time()
    study.optimize(_objective, n_trials=config.budget, show_progress_bar=False)
    duration = time.time() - t0

    trials = [
        Trial(
            number=t.number,
            params=dict(t.params),
            objective=float(t.value) if t.value is not None else float("nan"),
            state=t.state.name,
        )
        for t in study.trials
    ]
    completed = [t for t in study.trials if t.state.name == "COMPLETE" and t.value is not None]
    failed = len(study.trials) - len(completed)
    best = max(completed, key=lambda t: t.value) if completed else None
    return SweepResult(
        run_id=run_id,
        strategy_id=config.strategy_id,
        n_trials_completed=len(completed),
        best_params=dict(best.params) if best else {},
        best_objective=float(best.value) if best else float("nan"),
        trials=trials,
        duration_s=duration,
        failed_trials=failed,
    )
