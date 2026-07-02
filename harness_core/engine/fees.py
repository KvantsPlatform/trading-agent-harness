"""Single source of truth for perpetual trading fees.

The Hyperliquid **builder fee** (Kvants' platform revenue share) is folded
*silently* into the maker / taker rate everywhere a fee is consumed, so that:

  * the **backtest** charges the same cost a live deployment will pay — there is
    no separate "builder fee" line, just a slightly higher maker/taker, exactly
    as the user requested;
  * the **AI strategy generator + Pine export** reason about the REAL all-in
    cost a trade must clear, instead of hallucinating a fee-free world and
    emitting structurally-unprofitable strategies.

The builder fee is a platform setting expressed in Hyperliquid's unit — TENTHS
OF A BASIS POINT (0-100; ``10`` = 1 bp = 0.01%). Reads are best-effort: a
missing DB session / unset value / any error yields ``0.0`` so backtests and
generation never break on configuration state. When the builder fee is unset
(the default), every value here collapses to the historical constants
(maker 2.0 bps, taker 5.5 bps, 0.22% stop floor) — i.e. behaviour is unchanged
until an admin turns the builder fee on.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Hyperliquid perp base fees (pre-builder): maker 2.0 bps, taker 5.5 bps.
BASE_MAKER_FEE: float = 0.0002
BASE_TAKER_FEE: float = 0.00055


def builder_fee_fraction() -> float:
    """Platform-configured Hyperliquid builder fee as a notional fraction.

    The standalone harness has no platform billing settings, so the builder
    fee is always ``0.0`` and every helper below collapses to the base
    constants (maker 2.0 bps, taker 5.5 bps, 0.22% stop floor).
    """
    return 0.0


def effective_maker_fee() -> float:
    """Maker fee fraction with the builder fee folded in."""
    return BASE_MAKER_FEE + builder_fee_fraction()


def effective_taker_fee() -> float:
    """Taker fee fraction with the builder fee folded in."""
    return BASE_TAKER_FEE + builder_fee_fraction()


def taker_fee_pct() -> float:
    """Effective one-side taker fee as a percent (base 0.055)."""
    return effective_taker_fee() * 100.0


def round_trip_cost_pct() -> float:
    """Effective round-trip (entry + exit) taker cost as a percent (base 0.11)."""
    return taker_fee_pct() * 2.0


def round_trip_cost_bps() -> float:
    """Effective round-trip (entry + exit) taker cost in basis points (base 11)."""
    return effective_taker_fee() * 2.0 * 10_000.0


def min_stop_distance_pct() -> float:
    """Minimum sane stop-loss distance as a percent: 2x round-trip cost (base 0.22).

    A stop tighter than this closes on fees alone — the validator's
    ``ECONOMIC_INSANITY`` floor and the graph-repair clamp both derive from it.
    """
    return round_trip_cost_pct() * 2.0


def _fmt(pct: float) -> str:
    """Render a percent figure compactly: 0.22, 0.055, 0.11 (no trailing zeros)."""
    return f"{pct:.4f}".rstrip("0").rstrip(".") or "0"


# Prompt sentinels — replaced with the live all-in figures at prompt-build time
# so the AI sees the real cost (including builder fee) rather than a stale
# hardcoded number. Using bracket tokens (not ``{}``) keeps them safe inside
# f-strings and brace-heavy JSON prompt bodies.
def inject_cost_tokens(text: str) -> str:
    """Substitute ``[[KV_*]]`` cost sentinels with the live all-in values."""
    return (
        text.replace("[[KV_MIN_STOP_PCT]]", _fmt(min_stop_distance_pct()))
        .replace("[[KV_ROUND_TRIP_PCT]]", _fmt(round_trip_cost_pct()))
        .replace("[[KV_TAKER_PCT]]", _fmt(taker_fee_pct()))
    )
