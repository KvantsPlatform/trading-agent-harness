"""Square-root impact model (Almgren-Chriss-style simplification).

impact_bps = k * sqrt(pct_of_10min_adv)

Below 0.1% of ADV the model returns 0 (noise floor — order too small to move the market).
"""
from __future__ import annotations

import math
from typing import Any

from harness_core.broker_venue_catalog import venue_spec


IMPACT_THRESHOLD_PCT_ADV = 0.1


def compute_impact(*, venue: str, notional_usd: float) -> dict[str, Any]:
    """Returns {impact_bps, mode, detail}."""
    spec = venue_spec(venue)
    cost_profile = (spec or {}).get("cost_profile", {})
    if not cost_profile:
        return {"impact_bps": 0.0, "mode": "unknown-venue", "detail": {"venue": venue}}

    adv = cost_profile.get("typical_10min_adv_usd", 0)
    k = cost_profile.get("impact_coefficient", 0.0)
    if adv <= 0 or k <= 0:
        return {"impact_bps": 0.0, "mode": "no-coefficient", "detail": {}}

    pct_adv = (notional_usd / adv) * 100.0
    if pct_adv < IMPACT_THRESHOLD_PCT_ADV:
        return {"impact_bps": 0.0, "mode": "below-threshold", "detail": {"pct_adv": pct_adv}}

    impact = k * math.sqrt(pct_adv)
    return {"impact_bps": impact, "mode": "square-root", "detail": {"pct_adv": pct_adv, "k": k}}
