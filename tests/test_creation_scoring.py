from harness_core.engine.creation.scoring import score_candidate


def test_score_candidate_rewards_robust_oos_performance():
    strong = score_candidate({
        "candidate_id": "strong",
        "oos_sharpe": 1.4,
        "walk_forward_efficiency": 0.72,
        "parameter_stability": 0.8,
        "factor_residual_alpha": 0.45,
        "cost_survival": 0.9,
        "trade_count": 90,
        "node_count": 14,
        "p_hacking_flags": 0,
    })
    weak = score_candidate({
        "candidate_id": "weak",
        "oos_sharpe": 0.25,
        "walk_forward_efficiency": 0.2,
        "parameter_stability": 0.3,
        "factor_residual_alpha": 0.05,
        "cost_survival": 0.4,
        "trade_count": 8,
        "node_count": 40,
        "p_hacking_flags": 2,
    })

    assert strong["score"] > weak["score"]
    assert strong["grade"] in {"A", "B"}
    assert "low_trade_count" in weak["penalties"]
    assert "p_hacking_flags" in weak["penalties"]


def test_score_candidate_penalizes_complexity_and_cost_fragility():
    base = score_candidate({
        "candidate_id": "base",
        "oos_sharpe": 1.0,
        "walk_forward_efficiency": 0.65,
        "parameter_stability": 0.7,
        "factor_residual_alpha": 0.3,
        "cost_survival": 0.8,
        "trade_count": 60,
        "node_count": 12,
    })
    fragile = score_candidate({
        "candidate_id": "fragile",
        "oos_sharpe": 1.0,
        "walk_forward_efficiency": 0.65,
        "parameter_stability": 0.7,
        "factor_residual_alpha": 0.3,
        "cost_survival": 0.2,
        "trade_count": 60,
        "node_count": 42,
    })

    assert fragile["score"] < base["score"]
    assert "complex_graph" in fragile["penalties"]
    assert "cost_fragile" in fragile["penalties"]

