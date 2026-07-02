"""Catalogs for broker credentials and deployable runtime venues.

Crypto venue metadata is derived from the unified exchange adapter
(`harness_core.exchanges.ccxt_adapter.VENUE_REGISTRY`): hand-curated venues with
full metadata (cost profile, settle currency, credential field map,
ccxt options) that have been tested end-to-end for live trading.

Alpaca (stock broker) is defined inline because CCXT doesn't cover
traditional stock brokers.

`SUPPORTED_VENUES` is the deploy/runtime catalog that `/api/deploy` and
`/api/manage/deploy` validate against.

`SUPPORTED_CREDENTIAL_VENUES` is the broader credential-management
catalog exposed by `/api/broker-credentials/venues`. Today it mirrors
the deploy catalog so users cannot save credentials for venues the
runtime would later reject.
"""
from __future__ import annotations

import logging
from typing import Any

from harness_core.exchanges.ccxt_adapter import VENUE_REGISTRY, list_venue_configs

logger = logging.getLogger(__name__)

# ─── Credential-only discovery helpers ──────────────────────────────────────
#
# Keep these defaults available for a future credential-only catalog, but do
# not add them to SUPPORTED_VENUES. The deploy/runtime catalog must only list
# adapters the live runner has explicit coverage for.

_AUTO_TAKER_FEE = 0.0006
_AUTO_MAKER_FEE = 0.0002
_AUTO_FUNDING_HOURS = 8.0
_AUTO_MIN_LOT_USD = 5.0
_AUTO_TYPICAL_ADV = 5_000_000.0
_AUTO_IMPACT = 1.0
_AUTO_SLIPPAGE_BPS = 5.0


def _discover_ccxt_swap_exchanges() -> list[str]:
    """List every CCXT exchange that exposes swap or futures markets.

    Falls back to an empty list if ccxt isn't importable (test env).
    """
    try:
        import ccxt  # type: ignore
    except Exception:  # noqa: BLE001
        logger.warning("[venue-catalog] ccxt not importable — auto-discovery skipped")
        return []
    discovered: list[str] = []
    for name in getattr(ccxt, "exchanges", []) or []:
        try:
            cls = getattr(ccxt, name, None)
            if cls is None:
                continue
            ex = cls()
            has = getattr(ex, "has", {}) or {}
            if has.get("swap") or has.get("future"):
                discovered.append(name)
        except Exception:  # noqa: BLE001
            # Skip any exchange that fails to construct — proxy required,
            # missing options, etc.  Hand-curated registry covers these
            # explicitly when they matter.
            continue
    return discovered


def _humanise_venue_id(venue_id: str) -> str:
    """Build a UI-friendly label from a ccxt exchange id."""
    return venue_id.replace("_", " ").replace("-", " ").title()


def _auto_venue_entry(venue_id: str) -> dict[str, Any]:
    """Best-effort venue entry for a CCXT exchange not in the hand-curated registry."""
    return {
        "id": venue_id,
        "label": _humanise_venue_id(venue_id),
        "kind": "cex",
        "type": "CEX",
        "settle": "USDT",
        "fields": ["api_key", "api_secret"],
        "ccxt_supported": True,
        # Flag so the frontend can warn "this venue isn't hand-tested yet".
        "auto_discovered": True,
        "cost_profile": {
            "taker_fee": _AUTO_TAKER_FEE,
            "maker_fee": _AUTO_MAKER_FEE,
            "funding_cadence_hours": _AUTO_FUNDING_HOURS,
            "min_lot_usd": _AUTO_MIN_LOT_USD,
            "typical_10min_adv_usd": _AUTO_TYPICAL_ADV,
            "impact_coefficient": _AUTO_IMPACT,
            "default_slippage_bps_per_pct_adv": _AUTO_SLIPPAGE_BPS,
        },
    }


def _build_supported_venues() -> list[dict[str, Any]]:
    """Build the runtime-safe venue catalog: hand-curated registry + Alpaca."""
    venues: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # 1. Crypto venues — derived from the unified adapter registry (hand-curated)
    for cfg in list_venue_configs():
        entry: dict[str, Any] = {
            "id": cfg.venue_id,
            "label": cfg.label,
            "kind": cfg.kind,
            # `type` is the UI-facing pill label ("CEX" / "DEX") — distinct
            # from `kind` which is the lowercase internal category.  The
            # frontend uses `type` for the dashboard's venue chip, so we
            # expose it explicitly here to avoid client-side derivation.
            "type": cfg.exchange_type,
            # Settlement currency for the perp contract.  Frontend
            # displays this as a "settles in X" hint so users know which
            # stablecoin to fund the account with.
            "settle": cfg.settle_currency,
            "fields": list(cfg.credential_fields),
            "ccxt_supported": cfg.ccxt_id is not None,
            "auto_discovered": False,
        }
        # Serialize cost profile
        cp = cfg.cost_profile
        entry["cost_profile"] = {
            "taker_fee": cp.taker_fee,
            "maker_fee": cp.maker_fee,
            "funding_cadence_hours": cp.funding_cadence_hours,
            "min_lot_usd": cp.min_lot_usd,
            "typical_10min_adv_usd": cp.typical_10min_adv_usd,
            "impact_coefficient": cp.impact_coefficient,
            "default_slippage_bps_per_pct_adv": cp.default_slippage_bps_per_pct_adv,
        }
        venues.append(entry)
        seen_ids.add(cfg.venue_id)
        # Also reserve the ccxt id so auto-discovery doesn't double-add it
        # under a slightly-different label (e.g. our `kucoinfutures` and
        # ccxt's `kucoinfutures` share the same id).
        if cfg.ccxt_id:
            seen_ids.add(cfg.ccxt_id)

    # Alpaca stock broker — not in CCXT, defined inline.
    # Paper + live both go through the alpaca-py SDK; the runtime branches
    # on the venue id to use AlpacaExecutor instead of the ccxt-based
    # LiveExecutor. The ``capabilities`` block is surfaced via the credential
    # catalog so the dashboard can decide whether to offer Connect/OAuth.
    venues.append({
        "id": "alpaca",
        "label": "Alpaca",
        "kind": "stock_broker",
        "type": "STOCK",
        "settle": "USD",
        "fields": ["api_key", "api_secret"],
        "supported_modes": ["paper", "live"],
        "auto_discovered": False,
        "capabilities": {
            "market_data": True,
            "trading": True,
            "oauth_connect": True,
            "broker_api": True,
        },
        "cost_profile": {
            "taker_fee": 0.0,
            "maker_fee": 0.0,
            "funding_cadence_hours": 0.0,
            "min_lot_usd": 1.0,
            "typical_10min_adv_usd": 50_000_000,
            "impact_coefficient": 0.3,
            "default_slippage_bps_per_pct_adv": 1.5,
        },
        "ccxt_supported": False,
    })

    return venues


SUPPORTED_VENUES: list[dict[str, Any]] = _build_supported_venues()


# Back-compat alias for callers that imported the old standalone entry;
# the data now lives inside SUPPORTED_VENUES so removing duplicates
# avoids two-source-of-truth bugs.
ALPACA_CREDENTIAL_VENUE: dict[str, Any] = next(
    v for v in SUPPORTED_VENUES if v["id"] == "alpaca"
)


# All deploy venues are also credential-management venues. Keep the list
# distinct so a future credential-only venue (e.g. a read-only broker)
# can be appended without becoming deployable by accident.
SUPPORTED_CREDENTIAL_VENUES: list[dict[str, Any]] = list(SUPPORTED_VENUES)


def venue_spec(venue_id: str) -> dict[str, Any] | None:
    """Lookup helper. Returns the catalog entry or None for unknown
    ids. Save endpoint relies on None to reject bad venue values."""
    if not venue_id:
        return None
    return next((v for v in SUPPORTED_VENUES if v["id"] == venue_id), None)


def credential_venue_spec(venue_id: str) -> dict[str, Any] | None:
    """Lookup helper for the credential-management catalog."""
    if not venue_id:
        return None
    return next((v for v in SUPPORTED_CREDENTIAL_VENUES if v["id"] == venue_id), None)


def validate_venue_or_raise(venue_id: str) -> str:
    """Pydantic-friendly validator used by every endpoint that accepts
    a venue id from the dashboard. Raises ValueError with an
    actionable message listing the allowed values — Pydantic wraps
    that into a 422 the frontend can surface.

    Originally /api/deploy used a hardcoded Literal of three values
    and rejected dydx / gmx / kraken / coinbase even after the catalog
    learned about them. Centralising the check here means a new venue
    added to SUPPORTED_VENUES is automatically deployable, and no
    endpoint can drift out of sync again.
    """
    if venue_spec(venue_id) is None:
        allowed = ", ".join(sorted(v["id"] for v in SUPPORTED_VENUES))
        raise ValueError(
            f"Venue {venue_id!r} is not in the supported catalog. Allowed: {allowed}."
        )
    return venue_id
