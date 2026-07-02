"""Smoke test: recipe -> compile_recipe -> validate -> score.

Also compiles the shipped ``examples/recipes/*.json`` files so the examples
can never drift from the recipe compiler.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness_core import api
from harness_core.engine.creation.recipes import compile_recipe
from harness_core.engine.creation.scoring import score_candidate

EXAMPLES_RECIPES = Path(__file__).resolve().parent.parent / "examples" / "recipes"

RECIPE = {
    "family": "mean_reversion",
    "asset": "BTC/USDT:USDT",
    "timeframe": "1h",
    "exchange": "okx",
    "side": "long",
    "rsi_period": 14,
    "entry_level": 30,
    "direction": "crosses_below",
    "size_pct": 5,
    "leverage": 1,
    "stop_loss_pct": 3,
    "take_profit_pct": 6,
    "slippage_bps": 5,
}


def test_recipe_compiles_to_valid_graph():
    graph = compile_recipe(RECIPE)
    assert graph["nodes"] and graph["edges"]

    result = api.validate_graph_request(graph)
    assert result["ok"], f"recipe graph failed validation: {result['errors']}"


def test_score_with_fabricated_metrics():
    graph = compile_recipe(RECIPE)
    metrics = {
        "candidate_id": "candidate-001",
        "oos_sharpe": 1.2,
        "walk_forward_efficiency": 0.7,
        "parameter_stability": 0.8,
        "factor_residual_alpha": 0.3,
        "cost_survival": 0.85,
        "trade_count": 75,
        "node_count": len(graph["nodes"]),
        "p_hacking_flags": 0,
    }
    scored = score_candidate(metrics)
    assert scored["candidate_id"] == "candidate-001"
    assert 0.0 <= scored["score"] <= 100.0
    assert scored["grade"] in {"A", "B", "C", "D", "F"}
    # A healthy fabricated candidate should not be graded at the floor.
    assert scored["score"] > 40.0
    # P-hacking must hurt.
    hacked = score_candidate({**metrics, "p_hacking_flags": 3})
    assert hacked["score"] < scored["score"]


def test_unsupported_family_rejected():
    with pytest.raises(ValueError):
        compile_recipe({"family": "does-not-exist"})


@pytest.mark.parametrize(
    "filename",
    ["mean_reversion.json", "trend_following.json", "volatility_breakout.json"],
)
def test_example_recipes_compile_and_validate(filename):
    path = EXAMPLES_RECIPES / filename
    assert path.exists(), f"missing example recipe {path}"
    recipe = json.loads(path.read_text())
    assert recipe["family"] == filename.removesuffix(".json")

    graph = compile_recipe(recipe)
    result = api.validate_graph_request(graph)
    assert result["ok"], f"{filename} failed validation: {result['errors']}"
