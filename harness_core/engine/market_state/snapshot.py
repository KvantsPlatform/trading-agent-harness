"""Live market state snapshot for hypothesis-stage grounding."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass
class MarketState:
    venue: str
    asset: str
    timestamp: datetime
    spot_price: float
    perp_price: float | None
    basis_bps: float | None
    realized_vol_30d: float
    realized_vol_percentile_1y: float
    regime: str
    funding_rate_current: float | None
    funding_rate_8h_avg: float | None
    open_interest_usd: float | None
    next_funding_hours: float | None


# Indirection helpers — patched in tests, real impls will call ccxt + brain/regime.
def _fetch_spot_price(venue: str, asset: str) -> float:
    raise NotImplementedError("V1 stub; production wiring deferred")


def _fetch_perp_price(venue: str, asset: str) -> float | None:
    return None


def _fetch_realized_vol_30d(venue: str, asset: str) -> float:
    return 0.0


def _fetch_vol_percentile_1y(venue: str, asset: str) -> float:
    return 0.5


def _fetch_regime(venue: str, asset: str) -> str:
    return "low_vol_range"


def _fetch_funding_rate(venue: str, asset: str) -> tuple[float | None, float | None]:
    return (None, None)


def _fetch_open_interest(venue: str, asset: str) -> float | None:
    return None


def _next_funding_hours(venue: str) -> float | None:
    now = datetime.now(timezone.utc)
    if venue in ("binance", "bybit", "okx"):
        hours_since_midnight = now.hour + now.minute / 60.0
        cadence = 8.0
        next_offset = cadence - (hours_since_midnight % cadence)
        return next_offset if next_offset < cadence else 0.0
    if venue == "hyperliquid":
        return 1.0 - (now.minute / 60.0)
    return None


def current_market_state(*, venue: str, asset: str) -> MarketState:
    spot = _fetch_spot_price(venue, asset)
    perp = _fetch_perp_price(venue, asset)
    basis = ((perp - spot) / spot * 10_000) if perp is not None and spot > 0 else None
    vol30 = _fetch_realized_vol_30d(venue, asset)
    vol_pct = _fetch_vol_percentile_1y(venue, asset)
    regime = _fetch_regime(venue, asset)
    fr_curr, fr_avg = _fetch_funding_rate(venue, asset)
    oi = _fetch_open_interest(venue, asset)
    next_fund = _next_funding_hours(venue) if perp is not None else None
    return MarketState(
        venue=venue, asset=asset, timestamp=datetime.now(timezone.utc),
        spot_price=spot, perp_price=perp, basis_bps=basis,
        realized_vol_30d=vol30, realized_vol_percentile_1y=vol_pct,
        regime=regime,
        funding_rate_current=fr_curr, funding_rate_8h_avg=fr_avg,
        open_interest_usd=oi, next_funding_hours=next_fund,
    )


def market_state_to_markdown(ms: MarketState) -> str:
    lines = [
        f"# Market State — {ms.venue} / {ms.asset}",
        f"_Snapshot: {ms.timestamp.isoformat()}_",
        "",
        f"- Regime: **{ms.regime}**",
        f"- Realized vol (30d): {ms.realized_vol_30d:.2%}",
        f"- Realized vol percentile (1y): {ms.realized_vol_percentile_1y * 100:.0f}",
        f"- Spot: ${ms.spot_price:,.2f}",
    ]
    if ms.perp_price is not None:
        lines.append(f"- Perp: ${ms.perp_price:,.2f}")
        if ms.basis_bps is not None:
            lines.append(f"- Basis: {ms.basis_bps:.1f} bps")
    if ms.funding_rate_current is not None:
        lines.append(f"- Funding (current): {ms.funding_rate_current:.4%}")
        if ms.funding_rate_8h_avg is not None:
            lines.append(f"- Funding (8h avg): {ms.funding_rate_8h_avg:.4%}")
        if ms.next_funding_hours is not None:
            lines.append(f"- Next funding in: {ms.next_funding_hours:.1f}h")
    if ms.open_interest_usd is not None:
        lines.append(f"- Open interest: ${ms.open_interest_usd:,.0f}")
    return "\n".join(lines)
