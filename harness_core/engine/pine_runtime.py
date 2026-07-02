from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def pine_bar_runtime_values(
    timestamp: Any,
    *,
    bar_index: int,
    realtime: bool,
    timeframe: str | None = None,
) -> dict[str, Any]:
    """Pine globals for one closed bar.

    Imported Pine snippets often keep TradingView's wrapper:
    `if barstate.isconfirmed ... strategy.entry(...)`.  The custom-node
    interpreter only sees values we explicitly bind, so these globals must be
    supplied by both the Nautilus backtest and the live runner.
    """

    dt = _coerce_utc_datetime(timestamp)
    epoch_ms = int(dt.timestamp() * 1000)
    values: dict[str, Any] = {
        "barstate.isconfirmed": True,
        "barstate.isnew": True,
        "barstate.isfirst": bar_index <= 0,
        "barstate.islast": False,
        "barstate.islastconfirmedhistory": False,
        "barstate.ishistory": not realtime,
        "barstate.isrealtime": realtime,
        "time": epoch_ms,
        "timenow": epoch_ms,
        "year": dt.year,
        "month": dt.month,
        "dayofmonth": dt.day,
        "hour": dt.hour,
        "minute": dt.minute,
        "second": dt.second,
        # Pine dayofweek constants are Sunday=1 ... Saturday=7.
        "dayofweek": 1 if dt.isoweekday() == 7 else dt.isoweekday() + 1,
    }
    if timeframe:
        values.update(_timeframe_values(timeframe))
    return values


def _coerce_utc_datetime(timestamp: Any) -> datetime:
    if isinstance(timestamp, datetime):
        dt = timestamp
    elif isinstance(timestamp, (int, float)):
        # Nautilus bars pass nanoseconds. Milliseconds/seconds are included for
        # the pandas live runner and tests.
        value = float(timestamp)
        if value > 1e14:
            value /= 1e9
        elif value > 1e11:
            value /= 1e3
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    elif hasattr(timestamp, "to_pydatetime"):
        dt = timestamp.to_pydatetime()
    else:
        dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _timeframe_values(timeframe: str) -> dict[str, Any]:
    tf = str(timeframe).strip()
    minutes = _timeframe_minutes(tf)
    return {
        "timeframe.period": tf,
        "timeframe.isseconds": tf.endswith("s"),
        "timeframe.isminutes": minutes is not None and minutes < 60,
        "timeframe.isintraday": minutes is not None and minutes < 1440,
        "timeframe.isdaily": tf.endswith("d") or tf == "1d",
        "timeframe.isweekly": tf.endswith("w"),
        "timeframe.ismonthly": tf.endswith("M"),
    }


def _timeframe_minutes(timeframe: str) -> int | None:
    tf = timeframe.strip()
    try:
        if tf.endswith("s"):
            return 1
        if tf.endswith("m"):
            return int(tf[:-1] or "1")
        if tf.endswith("h"):
            return int(tf[:-1] or "1") * 60
        if tf.endswith("d"):
            return int(tf[:-1] or "1") * 1440
        if tf.isdigit():
            return int(tf)
    except ValueError:
        return None
    return None
