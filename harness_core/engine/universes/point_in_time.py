"""Point-in-time universe membership lookup."""
from __future__ import annotations
from datetime import datetime, timezone
from harness_core.engine.universes.snapshots import KNOWN_UNIVERSES


def pit_membership(*, universe_def: str, as_of: datetime) -> list[str]:
    """Return the universe membership AS IT WAS at the given date.
    Uses most recent snapshot <= as_of; falls back to earliest if as_of precedes all,
    or latest if as_of exceeds all."""
    if universe_def not in KNOWN_UNIVERSES:
        raise ValueError(f"unknown universe_def {universe_def!r}; "
                         f"known: {sorted(KNOWN_UNIVERSES.keys())}")
    snapshots = KNOWN_UNIVERSES[universe_def]
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    candidates = [s for s in snapshots
                  if datetime.fromisoformat(s["date"]).replace(tzinfo=timezone.utc) <= as_of]
    if not candidates:
        chosen = snapshots[0]
    else:
        chosen = max(candidates, key=lambda s: s["date"])
    return list(chosen["assets"])
