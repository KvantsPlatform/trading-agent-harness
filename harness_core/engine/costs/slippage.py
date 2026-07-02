"""Slippage estimator: walks orderbook if provided, falls back to ADV heuristic.

ADV heuristic: slippage_bps = pct_of_adv * default_slippage_bps_per_pct_adv

Orderbook mode walks levels: for a buy, consume asks bottom-up until notional filled;
slippage = (avg_fill_price - mid_price) / mid_price * 10_000 bps. Mirror for sell.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from harness_core.broker_venue_catalog import venue_spec


@dataclass
class BookLevel:
    price: float
    size_usd: float


@dataclass
class OrderBook:
    bids: list[BookLevel]              # sorted high -> low
    asks: list[BookLevel]              # sorted low -> high
    mid_price: float


DEFAULT_SLIPPAGE_BPS_PER_PCT_ADV = 2.5
DEFAULT_TYPICAL_ADV_USD = 10_000_000


def _walk_book(levels: list[BookLevel], notional_usd: float) -> float | None:
    """Walk levels consuming size. Returns avg_fill_price, or None if too thin."""
    remaining = notional_usd
    filled_cost = 0.0
    for level in levels:
        take = min(remaining, level.size_usd)
        filled_cost += take * level.price
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        return None
    return filled_cost / notional_usd


def estimate_slippage(
    *,
    venue: str,
    notional_usd: float,
    side: Literal["long", "short"],
    orderbook: OrderBook | None = None,
) -> dict[str, Any]:
    """Returns {slippage_bps, mode, detail}."""
    spec = venue_spec(venue)
    cost_profile = (spec or {}).get("cost_profile", {})

    if orderbook is not None:
        levels = orderbook.asks if side == "long" else orderbook.bids
        avg_fill = _walk_book(levels, notional_usd)
        if avg_fill is not None:
            slip = (avg_fill - orderbook.mid_price) / orderbook.mid_price * 10_000
            if side == "short":
                slip = -slip
            return {"slippage_bps": slip, "mode": "orderbook", "detail": {"avg_fill": avg_fill}}
        return {
            "slippage_bps": 50.0,
            "mode": "orderbook-thin",
            "detail": {"warning": "book too thin for notional, using 50 bps fallback"},
        }

    if cost_profile:
        adv = cost_profile.get("typical_10min_adv_usd", DEFAULT_TYPICAL_ADV_USD)
        slip_per_pct = cost_profile.get("default_slippage_bps_per_pct_adv", DEFAULT_SLIPPAGE_BPS_PER_PCT_ADV)
        pct_adv = (notional_usd / adv) * 100.0
        return {"slippage_bps": round(pct_adv * slip_per_pct, 12), "mode": "adv-heuristic", "detail": {"pct_adv": pct_adv}}

    pct_adv = (notional_usd / DEFAULT_TYPICAL_ADV_USD) * 100.0
    return {
        "slippage_bps": round(pct_adv * DEFAULT_SLIPPAGE_BPS_PER_PCT_ADV, 12),
        "mode": "adv-heuristic-default",
        "detail": {"pct_adv": pct_adv, "warning": f"unknown venue {venue}, using global default"},
    }
