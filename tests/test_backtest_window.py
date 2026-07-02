"""Tests for the bar-count guardrail.

User ask: "for the backtesting, before running it, make sure the bars
are not more than 12,000 otherwise the processing takes a lot of time.
If it is more than 12,000, then readjust the dates so that it is close
to 10,000."

These tests pin both halves: bar-count math is right for every
timeframe, and the trim moves `start_date` forward (not `end_date`
back) so the user's "as of today" anchor stays stable across
auto-refine iterations.
"""
from __future__ import annotations

from harness_core.engine.backtest_window import (
    MAX_BARS,
    TARGET_BARS,
    auto_adjust_window,
    compute_bars,
)


def test_compute_bars_one_year_of_1h_is_8760() -> None:
    """Exactly 1 year of 1-hour bars ≈ 8,760 — under the 12k cap so
    no trim fires for this common defaults case."""
    bars = compute_bars("2025-01-01", "2026-01-01", "1h")
    # +/- a day because of date boundary handling; 8,760 ± 24 is fine.
    assert 8_730 <= bars <= 8_790


def test_compute_bars_one_year_of_1m_is_half_million() -> None:
    bars = compute_bars("2025-01-01", "2026-01-01", "1m")
    assert 525_000 <= bars <= 526_500


def test_compute_bars_returns_zero_for_unknown_timeframe() -> None:
    assert compute_bars("2025-01-01", "2026-01-01", "7m") == 0


def test_compute_bars_returns_zero_for_inverted_window() -> None:
    assert compute_bars("2026-01-01", "2025-01-01", "1h") == 0


def test_auto_adjust_passes_through_when_under_cap() -> None:
    """6 months of 1h bars ≈ 4,380 — well under the 12k cap. Window
    untouched."""
    adj = auto_adjust_window("2025-07-01", "2026-01-01", "1h")
    assert adj.was_trimmed is False
    assert adj.start_date == "2025-07-01"
    assert adj.end_date == "2026-01-01"
    assert adj.original_bars == adj.adjusted_bars


def test_auto_adjust_trims_when_over_cap() -> None:
    """1 year of 1m = 525k bars — way over. Trim should produce a
    window close to TARGET_BARS (10k)."""
    adj = auto_adjust_window("2025-01-01", "2026-01-01", "1m")
    assert adj.was_trimmed is True
    # End date is preserved.
    assert adj.end_date == "2026-01-01"
    # Adjusted start is later than the original (we pulled forward).
    assert adj.start_date > "2025-01-01"
    # Bar count is close to the target (within 1 day's worth).
    assert TARGET_BARS - 1_440 <= adj.adjusted_bars <= TARGET_BARS + 1_440
    # Reason mentions both the original and adjusted counts.
    assert "525" in adj.reason  # original ~525k bars
    # Adjusted count is close to TARGET_BARS (10k). Exact number depends
    # on bar-size rounding at the date boundary; just confirm a "10," or
    # similar five-digit count appears.
    assert "10," in adj.reason or "10000" in adj.reason or "9," in adj.reason


def test_auto_adjust_keeps_end_anchor_for_auto_refine_stability() -> None:
    """Critical: the trim moves the START forward, not the end back.
    Without this, every auto-refine iteration would slip backwards
    through history, eventually testing on stale (or pre-listing)
    bars."""
    adj = auto_adjust_window("2024-01-01", "2025-11-01", "5m")
    assert adj.was_trimmed is True
    assert adj.end_date == "2025-11-01"  # end preserved
    assert adj.start_date > "2024-01-01"  # start moved forward


def test_auto_adjust_unknown_timeframe_passes_through() -> None:
    """Don't silently rewrite the window for an unknown TF — that
    masks bugs further downstream. Return as-is so the engine surfaces
    the "unknown TF" error normally."""
    adj = auto_adjust_window("2025-01-01", "2026-01-01", "7m")
    assert adj.was_trimmed is False
    assert adj.original_bars == 0
    assert adj.start_date == "2025-01-01"


def test_auto_adjust_5m_over_a_year_trims() -> None:
    """5-minute timeframe × 1 year = 105,120 bars — trim fires."""
    adj = auto_adjust_window("2025-01-01", "2026-01-01", "5m")
    assert adj.was_trimmed is True
    assert adj.adjusted_bars <= MAX_BARS
    assert adj.adjusted_bars >= TARGET_BARS - 100  # close to target


def test_auto_adjust_4h_over_three_years_trims() -> None:
    """4-hour × 3 years = ~6,570 bars — under cap. No trim."""
    adj = auto_adjust_window("2023-01-01", "2026-01-01", "4h")
    assert adj.was_trimmed is False


def test_auto_adjust_4h_over_six_years_trims() -> None:
    """4-hour × 6 years = ~13,140 bars — just over cap. Trim fires."""
    adj = auto_adjust_window("2020-01-01", "2026-01-01", "4h")
    assert adj.was_trimmed is True
    assert adj.adjusted_bars <= MAX_BARS


def test_max_bars_constant_is_12000() -> None:
    """Pin the ceiling so it can't drift silently."""
    assert MAX_BARS == 12_000
    assert TARGET_BARS == 10_000
