from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Literal


@dataclass
class WalkForwardConfig:
    strategy_id: str
    folds: int  # 3-10
    trials_per_fold: int  # ~50
    start: date
    end: date
    train_test_ratio: float = 0.7
    objective: Literal["sharpe", "sortino", "cagr"] = "sharpe"
    initial_capital: float = 10_000.0


@dataclass
class FoldResult:
    fold: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date
    best_params: dict
    is_sharpe: float  # In-sample (train) Sharpe
    oos_sharpe: float  # Out-of-sample (test) Sharpe
    oos_trades: int
    oos_total_return: float | None = None
    oos_max_dd: float | None = None


@dataclass
class WalkForwardResult:
    run_id: str
    strategy_id: str
    folds: list[FoldResult] = field(default_factory=list)
    wfe_score: float = 0.0
    duration_s: float = 0.0

    def compute_wfe(self) -> None:
        """Walk-Forward Efficiency: mean(OOS Sharpe) / mean(IS Sharpe).

        >= 0.5 typically considered robust; 0.3-0.5 borderline; <0.3 likely overfit.
        """
        if not self.folds:
            self.wfe_score = 0.0
            return
        mean_oos = sum(f.oos_sharpe for f in self.folds) / len(self.folds)
        mean_is = sum(f.is_sharpe for f in self.folds) / len(self.folds)
        self.wfe_score = mean_oos / mean_is if mean_is else 0.0


def split_folds(config: WalkForwardConfig) -> list[dict]:
    """Rolling-window fold splitting.

    Splits [start, end] into N equal segments; each segment is
    train_ratio * train + (1-train_ratio) * test. Successive segments
    shift forward so fold[i].train_end == fold[i].test_start.

    Returns a list of dicts: {fold, train_start, train_end, test_start, test_end}.
    """
    total_days = (config.end - config.start).days
    if total_days <= 0 or config.folds < 1:
        return []
    segment_days = total_days // config.folds
    if segment_days < 7:
        # Too small to split — return single fold over whole range.
        train_days = int(total_days * config.train_test_ratio)
        return [
            {
                "fold": 0,
                "train_start": config.start,
                "train_end": config.start + timedelta(days=train_days),
                "test_start": config.start + timedelta(days=train_days),
                "test_end": config.end,
            }
        ]
    folds = []
    for i in range(config.folds):
        seg_start = config.start + timedelta(days=i * segment_days)
        seg_end = seg_start + timedelta(days=segment_days)
        if seg_end > config.end:
            seg_end = config.end
        train_days = int(segment_days * config.train_test_ratio)
        train_end = seg_start + timedelta(days=train_days)
        folds.append(
            {
                "fold": i,
                "train_start": seg_start,
                "train_end": train_end,
                "test_start": train_end,
                "test_end": seg_end,
            }
        )
    return folds


def run_walk_forward(compiled, config: WalkForwardConfig) -> WalkForwardResult:
    """Run walk-forward optimization: per-fold sweep on train + OOS eval on test.

    For each fold:
      1. Run Bayesian sweep on train window (uses trials_per_fold budget).
      2. Apply best params from step 1, run backtest on test window.
      3. Record IS Sharpe (from sweep) and OOS Sharpe + trade count.

    Returns WalkForwardResult with WFE = mean(OOS) / mean(IS).
    """
    import time
    import uuid

    from harness_core.engine.backtest import run_backtest
    from harness_core.engine.sweep import SweepConfig, apply_trial_params, run_sweep

    # Match `sweep_objective`'s label-to-key mapping (sharpe → sharpe_ratio etc.).
    objective_metric_map = {
        "sharpe": "sharpe_ratio",
        "sortino": "sortino_ratio",
        "cagr": "total_return_pct",
    }
    oos_key = objective_metric_map.get(config.objective, config.objective)

    run_id = f"wf_{uuid.uuid4().hex[:8]}"
    folds = split_folds(config)
    fold_results: list[FoldResult] = []
    t0 = time.time()
    for f in folds:
        # 1. Train: Bayesian sweep on the train window
        train_cfg = SweepConfig(
            strategy_id=config.strategy_id,
            budget=config.trials_per_fold,
            start=f["train_start"],
            end=f["train_end"],
            objective=config.objective,
            initial_capital=config.initial_capital,
        )
        train_result = run_sweep(compiled, train_cfg)
        # 2. Test: evaluate best params on test window
        test_compiled = apply_trial_params(compiled, train_result.best_params)
        oos = run_backtest(
            test_compiled,
            start_date=str(f["test_start"]),
            end_date=str(f["test_end"]),
            initial_capital=config.initial_capital,
        )
        oos_metrics = oos.metrics or {}
        fold_results.append(
            FoldResult(
                fold=f["fold"],
                train_start=f["train_start"],
                train_end=f["train_end"],
                test_start=f["test_start"],
                test_end=f["test_end"],
                best_params=train_result.best_params,
                is_sharpe=train_result.best_objective,
                oos_sharpe=float(oos_metrics.get(oos_key) or 0.0),
                oos_trades=int(oos_metrics.get("trade_count") or 0),
                oos_total_return=oos_metrics.get("total_return_pct"),
                oos_max_dd=oos_metrics.get("max_drawdown_pct"),
            )
        )
    result = WalkForwardResult(
        run_id=run_id,
        strategy_id=config.strategy_id,
        folds=fold_results,
        duration_s=time.time() - t0,
    )
    result.compute_wfe()
    return result


def param_stability_matrix(wfr: WalkForwardResult) -> dict[str, dict]:
    """For each param, return {mean, std, min, max, per_fold[]}.

    Used by the frontend to render the parameter-stability heatmap —
    high std relative to mean = params drift across folds = likely overfit.
    """
    import statistics

    out: dict[str, dict] = {}
    if not wfr.folds:
        return out
    all_keys: set[str] = set()
    for f in wfr.folds:
        all_keys.update(f.best_params.keys())
    for key in all_keys:
        values = [f.best_params.get(key) for f in wfr.folds if f.best_params.get(key) is not None]
        if not values:
            continue
        try:
            numeric = [float(v) for v in values]
        except (TypeError, ValueError):
            continue
        out[key] = {
            "mean": statistics.mean(numeric),
            "std": statistics.stdev(numeric) if len(numeric) > 1 else 0.0,
            "min": min(numeric),
            "max": max(numeric),
            "per_fold": numeric,
        }
    return out


def persist_walk_forward(
    result: WalkForwardResult,
    stability: dict[str, dict] | None = None,
    root: Path | str = "data/walk_forward",
) -> Path:
    """Persist a WalkForwardResult to disk.

    Layout: {root}/{strategy_id}/{run_id}/result.json + folds.parquet.
    The folds.parquet has one row per fold with train/test dates, best params
    flattened as columns, and OOS metrics. The result.json holds the WFE
    score, duration, and the param-stability matrix (so the frontend can
    render the matrix without re-parsing the parquet).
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
                "wfe_score": result.wfe_score,
                "duration_s": result.duration_s,
                "param_stability": stability or {},
            },
            indent=2,
            default=str,
        )
    )
    if result.folds:
        df = pd.DataFrame(
            [
                {
                    "fold": f.fold,
                    "train_start": str(f.train_start),
                    "train_end": str(f.train_end),
                    "test_start": str(f.test_start),
                    "test_end": str(f.test_end),
                    "is_sharpe": f.is_sharpe,
                    "oos_sharpe": f.oos_sharpe,
                    "oos_trades": f.oos_trades,
                    "oos_total_return": f.oos_total_return,
                    "oos_max_dd": f.oos_max_dd,
                    **{f"param.{k}": v for k, v in f.best_params.items()},
                }
                for f in result.folds
            ]
        )
        df.to_parquet(out / "folds.parquet", index=False)
    return out
