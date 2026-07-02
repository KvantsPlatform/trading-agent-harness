"""Req 7 Phase 4 — a seed library of canonical formula-alpha templates.

The "pre-generated strategy repository" the product north star calls for, in
its research-engine form: a small curated set of *economically-motivated* alpha
TEMPLATES, each with `{placeholder}` integer params and a search range, ready to
be swept over by `engine/sweep.py:run_formula_sweep` (which evaluates each
candidate through the Numba-accelerated formula engine).

Honesty rule (matches the curriculum's): each template states the REGULARITY it
leans on AND where it fails. None of these is "an edge" — they are starting
points whose right horizon/regime the sweep is meant to find, and which still
have to clear the validation gate on out-of-sample data.

Every template here is cross-sectional (the formula engine's main mode: rank a
universe each bar). All ops are in the DSL whitelist; every entry is verified to
format + validate + evaluate clean on synthetic data by ``test_formula_templates``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FormulaTemplate:
    name: str
    template: str                       # str.format with {param} placeholders
    param_space: dict[str, tuple[int, int, int]]  # name -> (min, max, step)
    rationale: str                      # the regularity + where it fails (honest)
    mode: str = "cross_sectional"

    def fill(self, **params: int) -> str:
        return self.template.format(**params)

    def midpoint_expr(self) -> str:
        """Concrete expression at the mid of each param range — for smoke checks."""
        mid = {k: ((lo + hi) // 2) for k, (lo, hi, _step) in self.param_space.items()}
        return self.fill(**mid)


# ── The seed library ─────────────────────────────────────────────────────────
FORMULA_TEMPLATES: list[FormulaTemplate] = [
    FormulaTemplate(
        name="xs_momentum",
        template="rank(returns(close, {lookback}))",
        param_space={"lookback": (10, 60, 5)},
        rationale="Cross-sectional momentum: rank names by trailing return, long the leaders. "
        "Leans on the medium-horizon winners-keep-winning regularity; crashes hard in sharp reversals.",
    ),
    FormulaTemplate(
        name="xs_short_reversal",
        template="-rank(returns(close, {lookback}))",
        param_space={"lookback": (1, 5, 1)},
        rationale="Short-horizon reversal: fade the very-recent cross-sectional winners. "
        "Leans on overreaction-bounce; loses when momentum dominates and recent winners keep running.",
    ),
    FormulaTemplate(
        name="low_volatility",
        template="-rank(ts_std(returns(close, 1), {lookback}))",
        param_space={"lookback": (10, 40, 5)},
        rationale="Low-volatility tilt: long the calmest names by trailing return-vol. "
        "Leans on the low-vol anomaly; lags badly in risk-on melt-ups where high-beta leads.",
    ),
    FormulaTemplate(
        name="decay_momentum",
        template="rank(decay_linear(returns(close, 1), {lookback}))",
        param_space={"lookback": (5, 30, 5)},
        rationale="Recency-weighted momentum: weight recent daily returns heaviest before ranking. "
        "Smoother than raw momentum but the same directional bet — still crashes on reversals.",
    ),
    FormulaTemplate(
        name="trend_position",
        template="rank(ts_rank(close, {lookback}))",
        param_space={"lookback": (10, 50, 5)},
        rationale="Trend-position: rank names by where price sits in its own n-bar range; long those "
        "nearest their highs. Breakout-style regularity; whipsaws in range-bound regimes.",
    ),
    FormulaTemplate(
        name="price_volume_divergence",
        template="-rank(correlation(returns(close, 1), returns(volume, 1), {lookback}))",
        param_space={"lookback": (10, 40, 5)},
        rationale="Price-volume divergence: short names where return and volume-change move together "
        "(crowded), long where they decouple. A microstructure regularity; noisy on thin/inflated volume.",
    ),
]

_BY_NAME = {t.name: t for t in FORMULA_TEMPLATES}


def get_template(name: str) -> FormulaTemplate:
    return _BY_NAME[name]


def propose_templates_from_autocorrelation(
    acf: dict[str, dict[str, Any]],
    *,
    p_max: float = 0.05,
    min_abs_acf: float = 0.05,
) -> list[FormulaTemplate]:
    """Turn significant return-autocorrelation lags into candidate templates.

    Closes the discover→sweep loop for the autocorrelation miner
    (`engine/mining/autocorrelation.py`): mine returns → propose formula
    templates → `run_formula_sweep` refines the horizon → the gate judges.

    For each lag k with ``p_value <= p_max`` and ``|acf| >= min_abs_acf``:
      * acf > 0 (returns *persist*)  → MOMENTUM  ``rank(returns(close, {lookback}))``
      * acf < 0 (returns *reverse*)  → REVERSAL  ``-rank(returns(close, {lookback}))``
    The param range is a small band around k so the sweep tunes the exact horizon.
    Rationales are honest: they state the mined evidence AND where the form fails.
    Returns [] when nothing is significant (an honest empty discovery).
    """
    out: list[FormulaTemplate] = []
    for k_str, stat in acf.items():
        try:
            k = int(k_str)
        except (TypeError, ValueError):
            continue
        # NB: explicit None checks, NOT `x or default` — a p_value of exactly
        # 0.0 is the MOST significant case and `0.0 or 1.0` would wrongly coerce
        # it to 1.0 and drop the strongest lags.
        acf_raw = stat.get("acf")
        p_raw = stat.get("p_value")
        acf_k = float(acf_raw) if acf_raw is not None else 0.0
        p = float(p_raw) if p_raw is not None else 1.0
        if k < 1 or p > p_max or abs(acf_k) < min_abs_acf:
            continue
        lo, hi = max(1, k - 2), k + 2
        if acf_k > 0:
            tpl, kind = "rank(returns(close, {lookback}))", "momentum"
            why = (f"Mined: returns show significant POSITIVE autocorrelation at lag {k} "
                   f"(acf={acf_k:+.2f}, p={p:.3f}) → cross-sectional momentum candidate. "
                   "Fails when the persistence breaks — reversals punish it.")
        else:
            tpl, kind = "-rank(returns(close, {lookback}))", "reversal"
            why = (f"Mined: returns show significant NEGATIVE autocorrelation at lag {k} "
                   f"(acf={acf_k:+.2f}, p={p:.3f}) → cross-sectional reversal candidate. "
                   "Fails when momentum dominates and recent moves extend.")
        out.append(FormulaTemplate(
            name=f"mined_{kind}_lag{k}",
            template=tpl,
            param_space={"lookback": (lo, hi, 1)},
            rationale=why,
        ))
    return out


def sweep_library(
    formula_config: dict,
    config: Any,                        # engine.sweep.SweepConfig
    names: list[str] | None = None,
) -> dict[str, Any]:
    """Run `run_formula_sweep` over each library template (or a named subset).

    Returns ``{template_name: SweepResult}`` — a mini research campaign: for each
    canonical alpha, the best in-range param + every trial. Caller picks winners
    by SweepResult.best_objective (and should then gate them out-of-sample).
    """
    from harness_core.engine.sweep import run_formula_sweep

    chosen = [get_template(n) for n in names] if names else FORMULA_TEMPLATES
    results: dict[str, Any] = {}
    for tpl in chosen:
        fc = dict(formula_config)
        fc.setdefault("mode", tpl.mode)
        results[tpl.name] = run_formula_sweep(tpl.template, tpl.param_space, fc, config)
    return results
