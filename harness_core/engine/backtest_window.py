"""Backtest window guardrail — keeps the bar count bounded for auto-refine.

User report: on 1m timeframes, a 1-year backtest is 525,600 bars and
takes minutes to run on Render's Standard plan. The auto-refine loop
amplifies this — three iterations on a heavy window mean 15+ minutes
of compute and Render's 5-minute request timeout fires.

This module clamps the start date so the window never exceeds
`MAX_BARS` (12,000). When clamping fires, callers can show a notice
like "1m × 1 year = 525,600 bars — trimmed start to land at ~10,000".

The trim is one-sided: we keep `end_date` and pull `start_date` later.
That way auto-refine iterations remain anchored to the user's "as of
today" mental model rather than slipping backwards through history.

**The clamp is ONLY applied when `auto_refine=True` on the backtest
request.** Manual "Run Backtest" calls from the UI honour the exact
window the user configured even if it's heavy — they explicitly
chose that window and are willing to wait for the result. Silently
shortening it underneath them produced backtest results that didn't
match the visible date range and confused users. The clamp now only
fires for the LLM-driven auto-refine loop where the 3-iteration
multiplier makes the timeout otherwise unavoidable.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

# Hard ceiling: above this, the backtest is too slow on Render's
# Standard plan and risks hitting the 5-minute request timeout. The
# clamp pulls start_date forward until bar count is at or below the
# ceiling.
MAX_BARS: Final[int] = 12_000

# When clamping fires, we aim for `TARGET_BARS` (slightly below the
# ceiling) so a small extension by the user doesn't immediately re-trip
# the clamp. 10,000 is a reasonable "long-enough for statistical
# validity but fast" sweet spot.
TARGET_BARS: Final[int] = 10_000


# Mirror of data_service.ccxt_fetcher.TIMEFRAME_MS in minutes. Kept
# local so this module can be unit-tested without pulling in ccxt as a
# dependency.
_TIMEFRAME_MINUTES: Final[dict[str, int]] = {
    "1m":   1,
    "3m":   3,
    "5m":   5,
    "10m":  10,
    "15m":  15,
    "30m":  30,
    "1h":   60,
    "2h":   120,
    "4h":   240,
    "6h":   360,
    "8h":   480,
    "12h":  720,
    "1d":   1_440,
    "3d":   4_320,
    "1w":   10_080,
}


@dataclass(frozen=True)
class WindowAdjustment:
    """Outcome of `auto_adjust_window`.

    `was_trimmed` False → start/end unchanged, `original_bars == adjusted_bars`.
    `was_trimmed` True  → `start_date` was pulled forward; original_bars is
                          what the caller asked for, adjusted_bars is what
                          we'll actually run.
    """
    start_date: str
    end_date: str
    timeframe: str
    original_bars: int
    adjusted_bars: int
    was_trimmed: bool
    reason: str = ""


def _parse_date(s: str) -> datetime:
    """Permissive date parser — accepts ISO `YYYY-MM-DD` and the
    `DD/MM/YYYY` shape some frontend code emits."""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    # Last-ditch: ISO with time component, dropping trailing Z.
    return datetime.fromisoformat(s.replace("Z", "+00:00").replace("+00:00", ""))


def compute_bars(start_date: str, end_date: str, timeframe: str) -> int:
    """Return how many bars of `timeframe` fit between the two dates.

    Returns 0 when the timeframe is unknown or the window is degenerate
    (end <= start). Caller can interpret 0 as "no clamp needed" — there's
    nothing to backtest anyway.
    """
    mins = _TIMEFRAME_MINUTES.get(timeframe)
    if mins is None:
        return 0
    try:
        start = _parse_date(start_date)
        end = _parse_date(end_date)
    except ValueError:
        return 0
    diff = end - start
    total_minutes = int(diff.total_seconds() // 60)
    if total_minutes <= 0:
        return 0
    return total_minutes // mins


def auto_adjust_window(
    start_date: str,
    end_date: str,
    timeframe: str,
    *,
    max_bars: int = MAX_BARS,
    target_bars: int = TARGET_BARS,
) -> WindowAdjustment:
    """Clamp the window so bar count ≤ max_bars by pulling start forward.

    When the original window already fits, returns it unchanged.
    Otherwise replaces `start_date` with `end_date - target_bars * tf`.

    Unknown timeframes pass through unchanged — better to let the engine
    handle "unknown TF" than silently produce a different result.
    """
    bars = compute_bars(start_date, end_date, timeframe)
    if bars == 0:
        return WindowAdjustment(
            start_date=start_date,
            end_date=end_date,
            timeframe=timeframe,
            original_bars=0,
            adjusted_bars=0,
            was_trimmed=False,
        )
    if bars <= max_bars:
        return WindowAdjustment(
            start_date=start_date,
            end_date=end_date,
            timeframe=timeframe,
            original_bars=bars,
            adjusted_bars=bars,
            was_trimmed=False,
        )

    # Trim: keep end, pull start forward so the new window holds
    # target_bars.
    mins = _TIMEFRAME_MINUTES[timeframe]
    try:
        end = _parse_date(end_date)
    except ValueError:
        # If we can't parse the end date there's no safe way to trim —
        # return unchanged and let the engine surface the date error.
        return WindowAdjustment(
            start_date=start_date,
            end_date=end_date,
            timeframe=timeframe,
            original_bars=bars,
            adjusted_bars=bars,
            was_trimmed=False,
        )
    new_start = end - timedelta(minutes=target_bars * mins)
    new_start_str = new_start.strftime("%Y-%m-%d")
    adjusted = compute_bars(new_start_str, end_date, timeframe)
    return WindowAdjustment(
        start_date=new_start_str,
        end_date=end_date,
        timeframe=timeframe,
        original_bars=bars,
        adjusted_bars=adjusted,
        was_trimmed=True,
        reason=(
            f"{timeframe} × ({start_date} → {end_date}) = {bars:,} bars > {max_bars:,} cap. "
            f"Adjusted start to {new_start_str} for {adjusted:,} bars."
        ),
    )
