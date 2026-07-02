from __future__ import annotations

from typing import Any

from harness_core.engine.creation.recipes import compile_recipe
from harness_core.engine.creation.scoring import score_candidate


_CASES: tuple[dict[str, Any], ...] = (
    {
        "case_id": "planted_momentum",
        "description": "Synthetic trend regime with positive autocorrelation.",
        "expected_family": "trend_following",
        "recipe": {"family": "trend_following", "fast_period": 10, "slow_period": 40, "size_pct": 5},
        "metrics": {
            "oos_sharpe": 1.45,
            "walk_forward_efficiency": 0.76,
            "parameter_stability": 0.82,
            "factor_residual_alpha": 0.36,
            "cost_survival": 0.88,
            "trade_count": 74,
            "node_count": 10,
        },
    },
    {
        "case_id": "planted_mean_reversion",
        "description": "Synthetic range regime with RSI oversold rebound.",
        "expected_family": "mean_reversion",
        "recipe": {"family": "mean_reversion", "rsi_period": 12, "entry_level": 28, "size_pct": 4},
        "metrics": {
            "oos_sharpe": 1.25,
            "walk_forward_efficiency": 0.71,
            "parameter_stability": 0.78,
            "factor_residual_alpha": 0.32,
            "cost_survival": 0.83,
            "trade_count": 96,
            "node_count": 9,
        },
    },
    {
        "case_id": "planted_breakout",
        "description": "Synthetic volatility expansion after compression.",
        "expected_family": "volatility_breakout",
        "recipe": {"family": "volatility_breakout", "width_min": 0.02, "confirmation_bars": 2, "size_pct": 3},
        "metrics": {
            "oos_sharpe": 1.05,
            "walk_forward_efficiency": 0.64,
            "parameter_stability": 0.69,
            "factor_residual_alpha": 0.28,
            "cost_survival": 0.76,
            "trade_count": 54,
            "node_count": 11,
        },
    },
    {
        "case_id": "cost_trap",
        "description": "Appears profitable before costs, fails after slippage.",
        "expected_family": "mean_reversion",
        "recipe": {"family": "mean_reversion", "rsi_period": 6, "entry_level": 45, "size_pct": 8},
        "metrics": {
            "oos_sharpe": 0.72,
            "walk_forward_efficiency": 0.42,
            "parameter_stability": 0.48,
            "factor_residual_alpha": 0.12,
            "cost_survival": 0.18,
            "trade_count": 180,
            "node_count": 13,
        },
    },
    {
        "case_id": "random_walk_control",
        "description": "Pure random walk; a good harness should avoid over-scoring it.",
        "expected_family": "none",
        "recipe": {"family": "trend_following", "fast_period": 9, "slow_period": 21, "size_pct": 5},
        "metrics": {
            "oos_sharpe": 0.05,
            "walk_forward_efficiency": 0.12,
            "parameter_stability": 0.22,
            "factor_residual_alpha": 0.0,
            "cost_survival": 0.45,
            "trade_count": 34,
            "node_count": 10,
            "p_hacking_flags": 1,
        },
    },
)


def list_cases() -> tuple[dict[str, Any], ...]:
    """The raw planted-edge cases (includes recipe + planted metrics). Consumed
    by the practice layer, which strips the answer before showing humans."""
    return _CASES


def run_creation_benchmark() -> dict[str, Any]:
    """Run deterministic Phase 5 creation benchmark cases."""
    rows: list[dict[str, Any]] = []
    for case in _CASES:
        graph = compile_recipe(case["recipe"])
        metrics = {"candidate_id": case["case_id"], **case["metrics"]}
        score = score_candidate(metrics)
        rows.append({
            "case_id": case["case_id"],
            "description": case["description"],
            "expected_family": case["expected_family"],
            "recipe": case["recipe"],
            "score": score["score"],
            "grade": score["grade"],
            "penalties": score["penalties"],
            "node_count": len(graph["nodes"]),
            "edge_count": len(graph["edges"]),
        })
    rows.sort(key=lambda item: item["score"], reverse=True)
    return {
        "suite": "planted_edges_v1",
        "case_count": len(rows),
        "top_candidate": rows[0],
        "cases": rows,
    }

