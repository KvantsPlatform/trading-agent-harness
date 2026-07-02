"""Gate 1 — Fee-Adjusted Reality Check.

Given a SignalLoggerReport from Gate 0 and the venue's fee structure,
decide whether the signal is strong enough to survive trading costs.
"""
from __future__ import annotations

from typing import Any

from harness_core.signal_logger.analyzer import SignalLoggerReport


def fee_reality_check(
    *,
    report: SignalLoggerReport,
    venue_profile: dict[str, Any],
    triggers_per_day: float = 0.0,
) -> dict[str, Any]:
    if report.best_horizon is None:
        return {
            "verdict": "FAIL",
            "reason": "Gate 0 produced no significant horizon — nothing to fee-check.",
            "signal_cost_ratio": 0.0,
            "round_trip_cost_bps": float(venue_profile.get("round_trip_cost_bps", 0.0)),
            "break_even_hit_rate": 0.5,
            "current_hit_rate": 0.0,
            "expected_value_per_trade_bps": 0.0,
            "estimated_annual_return_pct": 0.0,
        }

    best = report.best_horizon
    taker_fee = float(venue_profile.get("taker_fee", 0.00055))
    slip_bps = float(venue_profile.get("estimated_slippage_bps", 5.0))
    round_trip_bps = (taker_fee * 2 * 10_000) + (slip_bps * 2)

    mean_ret = best.mean_return_bps
    hit_rate = best.hit_rate

    signal_cost_ratio = mean_ret / round_trip_bps if round_trip_bps > 0 else 0.0

    avg_win = max(mean_ret, 1e-6) * 1.5
    avg_loss = max(round_trip_bps, 1e-6)
    break_even_rate = avg_loss / (avg_win + avg_loss)

    ev_per_trade = (hit_rate * avg_win) - ((1 - hit_rate) * avg_loss) - round_trip_bps

    if triggers_per_day <= 0 and report.observation_days > 0:
        triggers_per_day = report.total_triggers / report.observation_days
    annual_ev_bps = ev_per_trade * triggers_per_day * 365
    annual_pct = annual_ev_bps / 100

    if signal_cost_ratio < 1.5 or ev_per_trade <= 0:
        verdict = "FAIL"
        reason = (
            f"Signal/cost ratio {signal_cost_ratio:.2f}× and EV per trade "
            f"{ev_per_trade:+.1f} bps. Costs eat the edge — not deployable."
        )
    elif signal_cost_ratio < 3.0:
        verdict = "WARNING"
        reason = (
            f"Signal/cost ratio {signal_cost_ratio:.2f}× (target ≥3×). "
            f"EV per trade +{ev_per_trade:.1f} bps — profitable but thin margin."
        )
    elif hit_rate < break_even_rate + 0.03:
        verdict = "WARNING"
        reason = (
            f"Hit rate {hit_rate:.1%} is only marginally above the break-even rate "
            f"({break_even_rate:.1%}). Small drift in conditions could flip it negative."
        )
    else:
        verdict = "PASS"
        reason = (
            f"Signal/cost ratio {signal_cost_ratio:.2f}×. EV +{ev_per_trade:.1f} bps/trade. "
            f"Hit rate {hit_rate:.1%} vs break-even {break_even_rate:.1%}. "
            f"Estimated annual: {annual_pct:.1f}% before funding."
        )

    return {
        "verdict": verdict,
        "reason": reason,
        "signal_cost_ratio": round(signal_cost_ratio, 2),
        "round_trip_cost_bps": round(round_trip_bps, 2),
        "break_even_hit_rate": round(break_even_rate, 3),
        "current_hit_rate": round(hit_rate, 3),
        "expected_value_per_trade_bps": round(ev_per_trade, 2),
        "estimated_annual_return_pct": round(annual_pct, 2),
        "triggers_per_day": round(triggers_per_day, 2),
    }
