"""Round-trip cost composition: fees + slippage + funding + impact."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from harness_core.broker_venue_catalog import venue_spec
from harness_core.engine.costs.funding import funding_accrual
from harness_core.engine.costs.impact import compute_impact
from harness_core.engine.costs.slippage import OrderBook, estimate_slippage


@dataclass
class CostBreakdown:
    taker_fee: float
    maker_fee: float
    slippage: float
    funding: float
    impact: float
    total: float
    per_unit_bps: float
    detail: dict[str, Any]


def round_trip_cost(
    *,
    venue: str,
    asset: str,
    notional_usd: float,
    side: Literal["long", "short"],
    hours_held: float,
    entry_time: datetime,
    funding_rate_per_window: float = 0.0,
    orderbook_entry: OrderBook | None = None,
    orderbook_exit: OrderBook | None = None,
    use_maker: bool = False,
) -> CostBreakdown:
    """Compose total round-trip cost in USD."""
    spec = venue_spec(venue)
    cp = (spec or {}).get("cost_profile", {})
    taker_rate = cp.get("taker_fee", 0.0006)
    maker_rate = cp.get("maker_fee", 0.0003)

    fee_rate = maker_rate if use_maker else taker_rate
    fee_both_legs = fee_rate * notional_usd * 2

    slip_entry = estimate_slippage(venue=venue, notional_usd=notional_usd, side=side, orderbook=orderbook_entry)
    slip_exit = estimate_slippage(
        venue=venue, notional_usd=notional_usd,
        side=("short" if side == "long" else "long"),
        orderbook=orderbook_exit,
    )
    slippage_usd = (slip_entry["slippage_bps"] + slip_exit["slippage_bps"]) / 10_000 * notional_usd

    funding_usd = funding_accrual(
        venue=venue, notional_usd=notional_usd, side=side,
        hours_held=hours_held, entry_time=entry_time,
        funding_rate_per_window=funding_rate_per_window,
    )

    imp = compute_impact(venue=venue, notional_usd=notional_usd)
    impact_usd = imp["impact_bps"] / 10_000 * notional_usd * 2

    taker_part = fee_both_legs if not use_maker else 0.0
    maker_part = fee_both_legs if use_maker else 0.0
    total = taker_part + maker_part + slippage_usd + funding_usd + impact_usd
    per_unit_bps = (total / notional_usd) * 10_000 if notional_usd > 0 else 0.0

    return CostBreakdown(
        taker_fee=taker_part, maker_fee=maker_part,
        slippage=slippage_usd, funding=funding_usd, impact=impact_usd,
        total=total, per_unit_bps=per_unit_bps,
        detail={
            "venue": venue, "asset": asset,
            "slippage_entry": slip_entry, "slippage_exit": slip_exit,
            "impact": imp, "hours_held": hours_held,
        },
    )
