"""Edge decay detection with bootstrap CI + permutation test + regime conditioning."""
from __future__ import annotations
from typing import Any

import numpy as np

from harness_core.engine.stats.bootstrap import block_bootstrap


_OVERALL_MIN_TRADES = 10


def _check_decay_for_pnls(pnls: list[float]) -> dict[str, Any]:
    """Statistical decay check on a single list of trade PnLs."""
    if len(pnls) < _OVERALL_MIN_TRADES:
        return {
            "status": "INSUFFICIENT_DATA",
            "reason": f"only {len(pnls)} trades; need {_OVERALL_MIN_TRADES}",
            "n_trades": len(pnls),
        }
    arr = np.asarray(pnls, dtype=float)
    mid = len(arr) // 2
    older = arr[:mid]
    recent = arr[mid:]

    older_mean = float(older.mean())
    recent_mean = float(recent.mean())
    deterioration = older_mean - recent_mean

    # Bootstrap CI on each half (block_size=1 since trades are independent samples)
    older_boots = block_bootstrap(older, n=1000, block_size=1, random_seed=42).mean(axis=1)
    recent_boots = block_bootstrap(recent, n=1000, block_size=1, random_seed=43).mean(axis=1)
    older_ci_low = float(np.quantile(older_boots, 0.025))
    older_ci_high = float(np.quantile(older_boots, 0.975))
    recent_ci_low = float(np.quantile(recent_boots, 0.025))
    recent_ci_high = float(np.quantile(recent_boots, 0.975))

    # Permutation test: shuffle group labels, count how often |shuffled diff| >= |real diff|
    n_perm = 1000
    rng = np.random.default_rng(44)
    combined = np.concatenate([older, recent])
    real_diff = older_mean - recent_mean
    perm_diffs = np.empty(n_perm)
    for i in range(n_perm):
        rng.shuffle(combined)
        perm_diffs[i] = combined[:mid].mean() - combined[mid:].mean()
    p_value = float((np.abs(perm_diffs) >= abs(real_diff)).sum() / n_perm)

    # Status logic
    if p_value <= 0.1 and recent_mean < 0 and (older_mean <= 0 or deterioration > 0.75 * abs(older_mean)):
        status = "FAIL"
        reason = (f"recent expectancy ${recent_mean:.2f} significantly worse than older "
                  f"${older_mean:.2f} (p={p_value:.3f})")
    elif p_value <= 0.1 and (recent_mean < 0 or recent_mean < older_mean * 0.7):
        status = "WARNING"
        reason = f"recent expectancy ${recent_mean:.2f} below older ${older_mean:.2f} (p={p_value:.3f})"
    elif recent_mean < 0 and older_mean < 0:
        # Persistently negative: not a "decay" event but the regime is broken.
        status = "WARNING"
        reason = f"expectancy persistently negative (older ${older_mean:.2f}, recent ${recent_mean:.2f})"
    elif p_value > 0.1:
        status = "PASS"
        reason = f"recent vs older mean shift not statistically significant (p={p_value:.3f})"
    else:
        status = "PASS"
        reason = "recent expectancy in line with older"

    return {
        "status": status,
        "reason": reason,
        "n_trades": len(pnls),
        "older_expectancy_usd": older_mean,
        "recent_expectancy_usd": recent_mean,
        "deterioration_usd": deterioration,
        "older_ci_low": older_ci_low,
        "older_ci_high": older_ci_high,
        "recent_ci_low": recent_ci_low,
        "recent_ci_high": recent_ci_high,
        "permutation_p_value": p_value,
    }


def check_edge_decay(
    closed_pnls: list[float] | None = None,
    closed_trades: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect edge decay.

    Backward compat: if closed_pnls (list of floats) is passed, runs pooled
    analysis with regime_conditioned=False.

    Phase 4 hardening: if closed_trades (list of {pnl, regime, ts} dicts) is
    passed, runs both pooled AND per-regime analyses; sets regime_conditioned=True.
    """
    if closed_trades is not None:
        per_regime: dict[str, Any] = {}
        regimes: set[str] = set()
        for t in closed_trades:
            regimes.add(t.get("regime") or "unknown")
        for regime in regimes:
            pnls = [t["pnl"] for t in closed_trades if (t.get("regime") or "unknown") == regime]
            per_regime[regime] = _check_decay_for_pnls(pnls)

        all_pnls = [t["pnl"] for t in closed_trades]
        pooled = _check_decay_for_pnls(all_pnls)

        regime_statuses = [r["status"] for r in per_regime.values() if r["status"] != "INSUFFICIENT_DATA"]
        if "FAIL" in regime_statuses:
            overall_status = "FAIL"
            overall_reason = "at least one regime shows statistically significant decay"
        elif "WARNING" in regime_statuses:
            overall_status = "WARNING"
            overall_reason = "at least one regime shows expectancy deterioration"
        elif regime_statuses:
            overall_status = "PASS"
            overall_reason = "no regime shows significant decay"
        else:
            overall_status = "INSUFFICIENT_DATA"
            overall_reason = "no regime has enough trades for analysis"

        return {
            **pooled,
            "status": overall_status,
            "reason": overall_reason,
            "regime_conditioned": True,
            "per_regime": per_regime,
        }

    if closed_pnls is None:
        return {
            "status": "INSUFFICIENT_DATA", "reason": "no data", "n_trades": 0,
            "regime_conditioned": False,
        }
    result = _check_decay_for_pnls(closed_pnls)
    result["regime_conditioned"] = False
    return result
