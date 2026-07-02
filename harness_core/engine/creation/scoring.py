from __future__ import annotations

from typing import Any


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _grade(score: float) -> str:
    if score >= 82:
        return "A"
    if score >= 68:
        return "B"
    if score >= 52:
        return "C"
    if score >= 35:
        return "D"
    return "F"


def score_candidate(metrics: dict[str, Any]) -> dict[str, Any]:
    """Score a strategy candidate on robust creation quality, not raw Sharpe."""
    oos_sharpe = float(metrics.get("oos_sharpe", 0.0))
    wfe = float(metrics.get("walk_forward_efficiency", 0.0))
    stability = float(metrics.get("parameter_stability", 0.0))
    residual_alpha = float(metrics.get("factor_residual_alpha", 0.0))
    cost_survival = float(metrics.get("cost_survival", 0.0))
    trade_count = int(metrics.get("trade_count", 0))
    node_count = int(metrics.get("node_count", 0))
    p_hacking_flags = int(metrics.get("p_hacking_flags", 0))

    components = {
        "oos_sharpe": _clamp((oos_sharpe + 0.5) / 2.5) * 30.0,
        "walk_forward_efficiency": _clamp(wfe) * 20.0,
        "parameter_stability": _clamp(stability) * 15.0,
        "factor_residual_alpha": _clamp(residual_alpha / 0.6) * 10.0,
        "cost_survival": _clamp(cost_survival) * 10.0,
        "trade_count_quality": _clamp(trade_count / 60.0) * 10.0,
        "simplicity": _clamp((35.0 - max(node_count, 0)) / 23.0) * 5.0,
    }

    penalties: dict[str, float] = {}
    if trade_count < 20:
        penalties["low_trade_count"] = 12.0
    if node_count > 30:
        penalties["complex_graph"] = 8.0
    if cost_survival < 0.35:
        penalties["cost_fragile"] = 10.0
    if p_hacking_flags > 0:
        penalties["p_hacking_flags"] = min(30.0, 10.0 * p_hacking_flags)
    if wfe < 0.25:
        penalties["walk_forward_fragile"] = 8.0

    raw = sum(components.values())
    score = round(_clamp(raw - sum(penalties.values()), 0.0, 100.0), 2)
    return {
        "candidate_id": str(metrics.get("candidate_id", "candidate")),
        "score": score,
        "grade": _grade(score),
        "components": {key: round(value, 2) for key, value in components.items()},
        "penalties": penalties,
        "metrics": {
            "oos_sharpe": oos_sharpe,
            "walk_forward_efficiency": wfe,
            "parameter_stability": stability,
            "factor_residual_alpha": residual_alpha,
            "cost_survival": cost_survival,
            "trade_count": trade_count,
            "node_count": node_count,
            "p_hacking_flags": p_hacking_flags,
        },
    }

