"""Perp funding accrual at venue-specific cadence.

Funding windows fire at fixed UTC boundaries (e.g. Binance 00:00 / 08:00 / 16:00).
A position pays/receives one funding settlement per window it crosses while open.
Convention: positive rate -> long pays short. So long's cost is +rate*notional;
short's cost is -rate*notional (cost is negative -> they receive).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from harness_core.broker_venue_catalog import venue_spec


def _windows_crossed(entry: datetime, hours_held: float, cadence_hours: float) -> int:
    """Count discrete funding-window boundaries crossed while position is open.

    A window fires at multiples of `cadence_hours` from UTC midnight. Position open at
    `entry` for `hours_held` hours crosses every boundary in [entry, entry+hours_held).
    """
    if hours_held <= 0:
        return 0
    if entry.tzinfo is None:
        entry = entry.replace(tzinfo=timezone.utc)
    midnight = entry.replace(hour=0, minute=0, second=0, microsecond=0)
    hours_since_midnight = (entry - midnight).total_seconds() / 3600.0
    remainder = hours_since_midnight % cadence_hours
    if remainder == 0:  # entry exactly on a boundary -> count it (half-open interval is left-inclusive)
        first_boundary_offset = 0.0
    else:
        first_boundary_offset = cadence_hours - remainder
    if hours_held <= first_boundary_offset:
        return 0
    delta = hours_held - first_boundary_offset
    extra = int(delta // cadence_hours)
    if delta % cadence_hours == 0:  # hold ends exactly on a boundary -> exclude it (right-exclusive)
        extra -= 1
    return 1 + extra


def funding_accrual(
    *,
    venue: str,
    notional_usd: float,
    side: Literal["long", "short"],
    hours_held: float,
    entry_time: datetime,
    funding_rate_per_window: float,
) -> float:
    """Total funding cost paid (positive) or received (negative) for the position."""
    spec = venue_spec(venue)
    cadence = (spec or {}).get("cost_profile", {}).get("funding_cadence_hours", 8.0)
    n_windows = _windows_crossed(entry_time, hours_held, cadence)
    sign = 1.0 if side == "long" else -1.0
    return sign * n_windows * funding_rate_per_window * notional_usd
