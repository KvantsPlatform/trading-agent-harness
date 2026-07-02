"""Event calendar with blackout-window filtering."""
from __future__ import annotations
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any


_DATA_PATH = Path(__file__).resolve().parent / "data" / "events.jsonl"


def load_events() -> list[dict[str, Any]]:
    """Parse all events from the JSONL file."""
    if not _DATA_PATH.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in _DATA_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        events.append(json.loads(line))
    return events


def events_in_window(
    *,
    start: datetime, end: datetime,
    types: list[str] | None = None,
    asset: str | None = None,
    impact: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter loaded events by date range + optional type/asset/impact."""
    all_events = load_events()
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    out: list[dict[str, Any]] = []
    for e in all_events:
        dt = datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
        if not (start <= dt <= end):
            continue
        if types and e.get("type") not in types:
            continue
        if asset and e.get("asset") != asset:
            continue
        if impact and e.get("impact") not in impact:
            continue
        out.append(e)
    return out


def is_in_blackout(
    *,
    timestamp: datetime,
    asset: str | None = None,
    blackout_minutes_before: int = 30,
    blackout_minutes_after: int = 60,
    types: list[str] | None = None,
) -> bool:
    """True if timestamp falls within a blackout window around any matching event."""
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    # Search window: events whose blackout window contains timestamp
    # event.date - before_min <= timestamp <= event.date + after_min
    # → event.date >= timestamp - after_min AND event.date <= timestamp + before_min
    search_start = timestamp - timedelta(minutes=blackout_minutes_after)
    search_end = timestamp + timedelta(minutes=blackout_minutes_before)
    events = events_in_window(start=search_start, end=search_end, types=types, asset=asset)
    return len(events) > 0
