"""Cost calibration: fees + slippage from live fills vs modeled costs."""
from __future__ import annotations
from typing import Any


def compute_realized_slippage_bps(fills: list[dict[str, Any]]) -> float:
    """Notional-weighted slippage in bps from fill_price vs expected_price.
    For buys: positive if fill_price > expected (paid more).
    For sells: positive if fill_price < expected (received less)."""
    if not fills:
        return 0.0
    total_weighted_slip = 0.0
    total_notional = 0.0
    for f in fills:
        side = f.get("side", "buy")
        fp_raw = f.get("fill_price")
        ep_raw = f.get("expected_price")
        notional_raw = f.get("notional")
        if fp_raw is None or ep_raw is None or notional_raw is None:
            continue
        fp = float(fp_raw)
        ep = float(ep_raw)
        notional = float(notional_raw)
        if ep <= 0 or notional <= 0:
            continue
        slip_pct = (fp - ep) / ep
        if side == "sell":
            slip_pct = -slip_pct
        slip_bps = slip_pct * 10_000
        total_weighted_slip += slip_bps * notional
        total_notional += notional
    return float(total_weighted_slip / total_notional) if total_notional > 0 else 0.0


def fallback_modeled_cost_bps(*, venue: str, notional_usd: float = 10_000.0) -> float | None:
    """When no backtest telemetry, fall back to broker_venue_catalog.cost_profile."""
    try:
        from harness_core.broker_venue_catalog import venue_spec
    except ImportError:
        return None
    spec = venue_spec(venue)
    if not spec:
        return None
    cp = spec.get("cost_profile") or {}
    taker = float(cp.get("taker_fee", 0))
    if taker == 0:
        return None
    fee_bps_round_trip = taker * 2 * 10_000
    slip_per_pct_adv = float(cp.get("default_slippage_bps_per_pct_adv", 1.5))
    adv = float(cp.get("typical_10min_adv_usd", 10_000_000))
    pct_adv = (notional_usd / adv) * 100.0
    slip_bps_round_trip = pct_adv * slip_per_pct_adv * 2
    return fee_bps_round_trip + slip_bps_round_trip


def check_cost_calibration(
    *,
    realized_fee_bps: float | None,
    modeled_cost_bps: float | None,
    realized_slippage_bps: float | None = None,
    modeled_slippage_bps: float | None = None,
    pass_ratio: float = 1.25,
    fail_ratio: float = 2.0,
) -> dict[str, Any]:
    """Compare realized total cost (fee+slip) vs modeled total cost."""
    if realized_fee_bps is None or modeled_cost_bps is None or modeled_cost_bps <= 0:
        return {"status": "INSUFFICIENT_DATA", "reason": "missing realized fees or modeled cost"}

    realized_total = realized_fee_bps + (realized_slippage_bps or 0)
    modeled_total = modeled_cost_bps + (modeled_slippage_bps or 0)
    ratio = realized_total / modeled_total if modeled_total > 0 else 0
    gap_bps = realized_total - modeled_total

    result: dict[str, Any] = {
        "realized_fee_bps": realized_fee_bps,
        "modeled_cost_bps": modeled_cost_bps,
        "realized_slippage_bps": realized_slippage_bps,
        "modeled_slippage_bps": modeled_slippage_bps,
        "realized_total_bps": realized_total,
        "modeled_total_bps": modeled_total,
        "gap_bps": gap_bps,
        "realized_to_modeled_ratio": ratio,
    }

    if ratio <= pass_ratio:
        result["status"] = "PASS"
        result["reason"] = f"realized {realized_total:.1f} bps within {pass_ratio:.2f}× of modeled {modeled_total:.1f} bps"
    elif ratio <= fail_ratio:
        result["status"] = "WARNING"
        result["reason"] = f"realized {realized_total:.1f} bps is {ratio:.2f}× modeled {modeled_total:.1f} bps"
    else:
        result["status"] = "FAIL"
        result["reason"] = f"realized {realized_total:.1f} bps is {ratio:.2f}× modeled — edge overstated"
    return result
