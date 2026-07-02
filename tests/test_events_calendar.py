from datetime import datetime, timezone, timedelta
from harness_core.engine.events.calendar import events_in_window, is_in_blackout, load_events


def test_load_events_returns_list():
    events = load_events()
    assert isinstance(events, list)
    assert len(events) >= 20


def test_events_in_window_filters_by_type():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 12, 31, tzinfo=timezone.utc)
    fomc = events_in_window(start=start, end=end, types=["FOMC"])
    assert all(e["type"] == "FOMC" for e in fomc)


def test_events_in_window_filters_by_impact():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 12, 31, tzinfo=timezone.utc)
    high = events_in_window(start=start, end=end, impact=["high"])
    assert all(e["impact"] == "high" for e in high)


def test_is_in_blackout_during_event():
    events = events_in_window(start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                               end=datetime(2024, 12, 31, tzinfo=timezone.utc),
                               types=["FOMC"])
    assert events, "test data must include FOMC events"
    fomc_time = datetime.fromisoformat(events[0]["date"].replace("Z", "+00:00"))
    test_time = fomc_time + timedelta(minutes=15)
    assert is_in_blackout(timestamp=test_time, types=["FOMC"])


def test_is_not_in_blackout_outside_window():
    events = events_in_window(start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                               end=datetime(2024, 12, 31, tzinfo=timezone.utc),
                               types=["FOMC"])
    assert events
    fomc_time = datetime.fromisoformat(events[0]["date"].replace("Z", "+00:00"))
    test_time = fomc_time + timedelta(days=1)
    assert not is_in_blackout(timestamp=test_time, types=["FOMC"])
