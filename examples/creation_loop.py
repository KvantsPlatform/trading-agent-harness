#!/usr/bin/env python3
"""Budgeted strategy-creation loop — the agent playbook, in pure Python.

Implements the "Minimal Creation Loop" from the agent creation playbook
without any LLM in the loop: seed recipes stand in for agent proposals and
deterministic parameter mutations stand in for agent mutations.

    1. Read the affordance map (what nodes/params/edges exist).
    2. Propose compact recipes (seed + mutations, within a fixed budget).
    3. Compile each recipe to a graph; validate it.
    4. Quick-backtest every valid candidate (synthetic data by default).
    5. Walk-forward the most promising candidates.
    6. Derive candidate metrics and score them.
    7. Record EVERY candidate — accepted or rejected — with lineage.
    8. Print a JSON report: winners plus why the losers were rejected.

Run it offline (deterministic, no exchange access):

    KVANTS_FORCE_SYNTHETIC=1 python examples/creation_loop.py

Everything here is real harness API; only the *metrics that need live
telemetry* (parameter_stability, factor_residual_alpha, cost_survival) use
declared neutral defaults — marked below — because a single quick backtest
cannot honestly estimate them.
"""
from __future__ import annotations

import copy
import json
import os
import sys

# Offline + deterministic unless the caller explicitly opts into real data.
os.environ.setdefault("KVANTS_FORCE_SYNTHETIC", "1")

from harness_core import api
from harness_core.engine.creation.affordance import build_affordance_map
from harness_core.engine.creation.recipes import compile_recipe
from harness_core.engine.creation.scoring import score_candidate

# ── Budget (the loop hard-stops at these numbers) ────────────────────────────
MAX_CANDIDATES = 9          # 3 families x (1 seed + 2 mutations)
WALK_FORWARD_TOP_N = 2      # only the best quick-backtest survivors get WF
BACKTEST_START = "2024-01-01"
BACKTEST_END = "2024-03-31"

SEED_RECIPES: list[dict] = [
    {
        "family": "mean_reversion",
        "asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "okx",
        "side": "long", "rsi_period": 14, "entry_level": 30,
        "direction": "crosses_below", "size_pct": 5, "leverage": 1,
        "stop_loss_pct": 3, "take_profit_pct": 6, "slippage_bps": 5,
    },
    {
        "family": "trend_following",
        "asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "okx",
        "side": "long", "fast_period": 12, "slow_period": 48,
        "cross_type": "cross_above", "size_pct": 5, "leverage": 1,
        "stop_loss_pct": 3, "trailing_stop_pct": 2,
        "trailing_activation_pct": 1, "slippage_bps": 5,
    },
    {
        "family": "volatility_breakout",
        "asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "okx",
        "side": "long", "bb_period": 20, "bb_std_dev": 2,
        "width_min": 0.02, "width_max": 999, "confirmation_bars": 2,
        "size_pct": 3, "leverage": 1, "stop_loss_pct": 3,
        "take_profit_pct": 6, "trailing_stop_pct": 2,
        "trailing_activation_pct": 1, "slippage_bps": 5,
    },
]

# Good first mutation operators (playbook): indicator period shift,
# threshold shift. One param per mutation — never many at once.
MUTATIONS: dict[str, list[tuple[str, str, float]]] = {
    "mean_reversion": [("rsi_period", "period_shift", 21), ("entry_level", "threshold_shift", 25)],
    "trend_following": [("fast_period", "period_shift", 9), ("slow_period", "period_shift", 60)],
    "volatility_breakout": [("bb_period", "period_shift", 30), ("confirmation_bars", "threshold_shift", 1)],
}


def propose_candidates() -> list[dict]:
    """Seed recipe per family + single-param mutations, within budget."""
    candidates: list[dict] = []
    for seed in SEED_RECIPES:
        family = seed["family"]
        seed_id = f"{family}-seed"
        candidates.append({"candidate_id": seed_id, "parent_id": None,
                           "mutation": "seed", "recipe": seed})
        for param, mutation_type, value in MUTATIONS.get(family, []):
            recipe = copy.deepcopy(seed)
            recipe[param] = value
            candidates.append({
                "candidate_id": f"{family}-{param}-{value}",
                "parent_id": seed_id,
                "mutation": f"{mutation_type}:{param}={value}",
                "recipe": recipe,
            })
    return candidates[:MAX_CANDIDATES]


def evaluate(candidate: dict) -> dict:
    """Compile → validate → quick backtest. Returns a lineage record."""
    record = dict(candidate)
    record["family"] = candidate["recipe"]["family"]

    graph = compile_recipe(candidate["recipe"])
    record["node_count"] = len(graph["nodes"])

    validation = api.validate_graph_request(graph)
    if not validation["ok"]:
        record.update(status="rejected", rejection_reason="validation_failed",
                      errors=validation["errors"])
        return record

    try:
        backtest = api.run_backtest(api.BacktestRequest(
            graph_json=graph, start_date=BACKTEST_START, end_date=BACKTEST_END,
        ))
    except Exception as exc:  # noqa: BLE001 - a crash is a rejection, not an abort
        record.update(status="rejected", rejection_reason="backtest_error",
                      errors=[str(exc)])
        return record

    metrics = backtest.get("metrics", {})
    record["graph"] = graph
    record["backtest"] = {
        "total_return_pct": metrics.get("total_return_pct"),
        "sharpe_ratio": metrics.get("sharpe_ratio"),
        "max_drawdown_pct": metrics.get("max_drawdown_pct"),
        "win_rate": metrics.get("win_rate"),
        "trade_count": len(backtest.get("trades", [])),
    }
    if record["backtest"]["trade_count"] == 0:
        record.update(status="rejected", rejection_reason="zero_trades",
                      zero_trade_diagnosis=backtest.get("zero_trade_diagnosis"))
        return record

    record["status"] = "evaluated"
    return record


def walk_forward(record: dict) -> None:
    """Attach a walk-forward efficiency to a surviving candidate."""
    try:
        wf = api.walk_forward(api.WalkForwardRequest(
            graph_json=record["graph"], start_date=BACKTEST_START,
            end_date=BACKTEST_END, n_segments=3,
        ))
        record["walk_forward"] = {"wfe": wf.get("wfe"), "verdict": wf.get("verdict")}
    except Exception as exc:  # noqa: BLE001
        record["walk_forward"] = {"error": str(exc)}


def derive_metrics(record: dict) -> dict:
    """Candidate metrics for `score_candidate`.

    Honest parts: oos-style sharpe (quick backtest as proxy), walk-forward
    efficiency when computed, trade_count, node_count. Declared-neutral
    defaults (need telemetry/sweeps the quick loop does not run):
    parameter_stability, factor_residual_alpha, cost_survival.
    """
    bt = record["backtest"]
    wfe = (record.get("walk_forward") or {}).get("wfe")
    return {
        "candidate_id": record["candidate_id"],
        "oos_sharpe": bt["sharpe_ratio"] or 0.0,
        "walk_forward_efficiency": wfe if wfe is not None else 0.5,
        "parameter_stability": 0.5,     # neutral default — needs a sweep
        "factor_residual_alpha": 0.0,   # neutral default — needs factor decomposition
        "cost_survival": 0.5,           # neutral default — needs a cost-stress rerun
        "trade_count": bt["trade_count"],
        "node_count": record["node_count"],
        "p_hacking_flags": 0,
    }


def main() -> int:
    affordances = build_affordance_map()
    print(f"affordances: {len(affordances.get('nodes', affordances))} node specs available",
          file=sys.stderr)

    records = [evaluate(c) for c in propose_candidates()]

    survivors = [r for r in records if r["status"] == "evaluated"]
    survivors.sort(key=lambda r: r["backtest"]["sharpe_ratio"] or 0.0, reverse=True)
    for record in survivors[:WALK_FORWARD_TOP_N]:
        walk_forward(record)

    for record in survivors:
        scored = score_candidate(derive_metrics(record))
        record["score"] = scored["score"]
        record["grade"] = scored["grade"]
        record["penalties"] = scored["penalties"]
        record["status"] = "accepted" if scored["score"] >= 40.0 else "rejected"
        if record["status"] == "rejected":
            record["rejection_reason"] = "low_score"

    ranked = sorted((r for r in records if "score" in r),
                    key=lambda r: r["score"], reverse=True)
    report = {
        "budget": {"max_candidates": MAX_CANDIDATES,
                   "walk_forward_top_n": WALK_FORWARD_TOP_N,
                   "window": [BACKTEST_START, BACKTEST_END]},
        "candidates_evaluated": len(records),
        "winner": ({k: ranked[0][k] for k in
                    ("candidate_id", "family", "mutation", "parent_id",
                     "score", "grade", "backtest")} if ranked else None),
        "lineage": [
            {k: r.get(k) for k in
             ("candidate_id", "parent_id", "family", "mutation", "status",
              "rejection_reason", "score", "grade", "backtest", "walk_forward")}
            for r in records
        ],
    }
    print(json.dumps(report, indent=2, default=str))
    return 0 if ranked else 1


if __name__ == "__main__":
    raise SystemExit(main())
