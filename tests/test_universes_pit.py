from datetime import datetime, timezone
from harness_core.engine.universes.point_in_time import pit_membership
from harness_core.engine.universes.snapshots import TOP_10_BY_MCAP_HISTORY


def test_snapshots_have_required_dates():
    dates = [s["date"] for s in TOP_10_BY_MCAP_HISTORY]
    assert any("2022" in d for d in dates), "missing 2022 snapshots"
    assert any("2024" in d for d in dates), "missing 2024 snapshots"


def test_pit_returns_assets_for_known_date():
    members = pit_membership(universe_def="top_10_by_mcap",
                              as_of=datetime(2022, 5, 1, tzinfo=timezone.utc))
    assert isinstance(members, list)
    assert len(members) >= 5


def test_pit_2022_differs_from_today():
    members_2022 = pit_membership(universe_def="top_10_by_mcap",
                                    as_of=datetime(2022, 4, 1, tzinfo=timezone.utc))
    members_today = pit_membership(universe_def="top_10_by_mcap",
                                     as_of=datetime(2026, 5, 14, tzinfo=timezone.utc))
    assert set(members_2022) != set(members_today)


def test_pit_falls_back_for_future_date():
    members = pit_membership(universe_def="top_10_by_mcap",
                              as_of=datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert isinstance(members, list)


def test_pit_unknown_universe_def_raises():
    import pytest
    with pytest.raises(ValueError):
        pit_membership(universe_def="totally_made_up",
                       as_of=datetime(2024, 1, 1, tzinfo=timezone.utc))
