"""Task 5.2 — Walk-forward smoke test on synthetic data.

Building a TRUE overfit-vs-robust pair on synthetic data is non-trivial:
synthetic GBM has no regime structure for the optimizer to overfit to.
This test is therefore a smoke gate — it confirms `run_walk_forward`
completes on the minimal runnable graph with a tiny budget and emits a
sane shape:

  * `wfe_score` is a finite float (NaN/Inf would mean a divide bug).
  * `len(result.folds) == folds`.
  * Each fold has valid `is_sharpe` and `oos_sharpe` floats (0.0 is OK
    on synthetic data — what we want to catch is None/NaN/exceptions).

Real overfit-detection accuracy lives behind real-data backtests; this
test only guards the wiring.
"""
import math
import os

os.environ.setdefault("KVANTS_FORCE_SYNTHETIC", "1")

from datetime import date

import pytest

pytest.importorskip("nautilus_trader")
pytest.importorskip("optuna")

from harness_core.compiler.compiler import compile_graph
from harness_core.engine.walk_forward import WalkForwardConfig, run_walk_forward


@pytest.mark.slow
def test_walk_forward_smoke_on_synthetic_data(minimal_runnable_graph) -> None:
    # Make rsi.period tunable so each fold's sweep has something to optimize.
    minimal_runnable_graph["nodes"][1]["data"]["params"]["period"] = {
        "value": 14,
        "min": 5,
        "max": 30,
        "step": 5,
        "label": "RSI Length",
    }
    compiled = compile_graph(minimal_runnable_graph, strategy_id="wf_sanity")
    config = WalkForwardConfig(
        strategy_id="wf_sanity",
        folds=2,
        trials_per_fold=3,
        start=date(2024, 1, 1),
        end=date(2024, 3, 1),  # ~2 months
    )
    result = run_walk_forward(compiled, config)

    # Shape: two folds came back, WFE is a finite number.
    assert len(result.folds) == 2, f"expected 2 folds, got {len(result.folds)}"
    assert isinstance(result.wfe_score, float)
    assert math.isfinite(result.wfe_score), (
        f"wfe_score must be finite (NaN/Inf indicates a divide bug); got {result.wfe_score}"
    )

    # Each fold must report valid IS + OOS Sharpe (0.0 acceptable on synthetic).
    for f in result.folds:
        assert isinstance(f.is_sharpe, float)
        assert isinstance(f.oos_sharpe, float)
        assert math.isfinite(f.is_sharpe), (
            f"fold {f.fold} is_sharpe is non-finite: {f.is_sharpe}"
        )
        assert math.isfinite(f.oos_sharpe), (
            f"fold {f.fold} oos_sharpe is non-finite: {f.oos_sharpe}"
        )
