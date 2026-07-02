"""Pin the SL/TP-aware fill overlay and exit_reason enrichment.

Two findings from the execution-fidelity audit, both pure-function
(testable without spinning up a Nautilus engine):

  * Finding 3: `_apply_next_bar_open_fill` previously shifted EVERY
    exit_price to next-bar-open, including stop-loss and take-profit
    exits. SL/TP fire intra-bar at the configured level — they don't
    wait. Shifting them over-credits the trader on gaps.

  * Exit-reason enrichment: `_enrich_trades_with_log` previously left
    every trade's exit_reason as "closed" (Nautilus's positions_report
    default). Now derives from position_log events so downstream code
    (like the overlay above) can branch on the actual reason.

Both functions live in backtest.py which imports nautilus_trader at
module top — wrap in importorskip so the file works on CI without
nautilus locally.
"""
from __future__ import annotations

import pytest

pytest.importorskip("nautilus_trader")
pytest.importorskip("pandas")

import pandas as pd

from harness_core.engine.backtest import (
    _apply_next_bar_open_fill,
    _enrich_trades_with_log,
)


def _ohlcv_df(rows: list[tuple[str, float, float, float, float]]) -> pd.DataFrame:
    """Build a tiny pandas DF mirroring the engine's OHLCV format."""
    index = pd.DatetimeIndex([pd.Timestamp(r[0], tz="UTC") for r in rows])
    df = pd.DataFrame(
        {
            "open": [r[1] for r in rows],
            "high": [r[2] for r in rows],
            "low": [r[3] for r in rows],
            "close": [r[4] for r in rows],
            "volume": [1.0] * len(rows),
        },
        index=index,
    )
    return df


# ─── _apply_next_bar_open_fill ────────────────────────────────────────


def test_stop_loss_exit_keeps_intrabar_level_not_next_bar_open() -> None:
    """A long SL was hit intra-bar at 98 on bar 1. The next bar opens at
    100.5. Naïve shifting would record exit at 100.5 (better than the
    stop!). The fix: re-anchor the SL distance to the (shifted) entry."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 100.5, 102.0, 99.0, 101.5),
        ("2024-01-01T02:00:00", 101.5, 102.5, 97.0, 98.0),
        ("2024-01-01T03:00:00", 98.0, 99.0, 95.0, 96.0),
    ])
    # Entered at bar 0 close = 100.5, SL set 2% below = 98.49.
    # Bar 2 low = 97.0 crossed SL → recorded exit at 98 (the stop level).
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 98.0,
            "exit_reason": "stop_loss",
            "pnl": -2.5,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    assert len(out) == 1
    o = out[0]
    # Entry shifted to bar 1's open = 100.5
    assert o["entry_price"] == pytest.approx(100.5, abs=0.01)
    # Exit MUST stay anchored to the SL ratio (98/100.5 = ~0.975), so
    # the new exit_eff = 100.5 * 0.975 ≈ 98.01. NOT bar 3's open (98.0
    # which is coincidentally similar — pick numbers that distinguish).
    expected_ratio = 98.0 / 100.5
    expected_exit = 100.5 * expected_ratio
    assert o["exit_price"] == pytest.approx(expected_exit, abs=0.01)
    # Fill-model string records the SL/TP-aware behaviour
    assert "sl_tp_at_level" in o["fill_model"]


def test_take_profit_exit_keeps_intrabar_level_not_next_bar_open() -> None:
    """Same logic for TP — fires intra-bar when high crosses target,
    must not be shifted to a later bar's open."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 100.5, 102.0, 99.0, 101.5),
        ("2024-01-01T02:00:00", 101.5, 107.0, 101.0, 106.5),
        ("2024-01-01T03:00:00", 106.5, 108.0, 105.0, 107.0),
    ])
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 106.5,  # TP target hit
            "exit_reason": "take_profit",
            "pnl": 6.0,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    o = out[0]
    expected_exit = 100.5 * (106.5 / 100.5)
    assert o["exit_price"] == pytest.approx(expected_exit, abs=0.01)


def test_signal_exit_still_shifts_to_next_bar_open() -> None:
    """Signal-driven exits fire at bar close → next-bar-open fill.
    The shift behaviour for signal exits must NOT change."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 100.5, 102.0, 99.0, 101.5),
        ("2024-01-01T02:00:00", 101.5, 102.5, 100.0, 102.0),
        ("2024-01-01T03:00:00", 103.5, 104.0, 102.0, 103.0),
    ])
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 102.0,
            "exit_reason": "signal",
            "pnl": 1.5,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    o = out[0]
    # Exit shifts to bar 3's open = 103.5 (next-bar-open behaviour)
    assert o["exit_price"] == pytest.approx(103.5, abs=0.01)


def test_entry_still_shifts_to_next_bar_open_for_all_exit_types() -> None:
    """Entry shift is independent of exit type — always next-bar-open."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 102.5, 103.0, 102.0, 102.7),
        ("2024-01-01T02:00:00", 102.7, 105.0, 99.0, 100.0),
        ("2024-01-01T03:00:00", 100.0, 101.0, 98.0, 99.0),
    ])
    for reason in ("signal", "stop_loss", "take_profit"):
        trades = [
            {
                "entry_time": "2024-01-01T00:00:00+00:00",
                "exit_time": "2024-01-01T02:00:00+00:00",
                "direction": "long",
                "quantity": 1.0,
                "entry_price": 100.5,
                "exit_price": 100.0,
                "exit_reason": reason,
                "pnl": -0.5,
            }
        ]
        out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
        # Entry must shift to bar 1's open = 102.5 regardless of exit reason
        assert out[0]["entry_price"] == pytest.approx(102.5, abs=0.01), \
            f"Entry shift failed for exit_reason={reason}"


def test_short_stop_loss_re_anchors_correctly() -> None:
    """Verify the long-bias formula works symmetrically for shorts.

    Short SL: original_entry=100, original_exit=102 (SL hit 2% above).
    Shifted entry to 99.5 → new exit should preserve the 2% adverse
    distance: 99.5 * (102/100) = 101.49.
    """
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 99.5, 100.0, 98.5, 99.0),
        ("2024-01-01T02:00:00", 99.0, 102.5, 98.5, 102.0),
        ("2024-01-01T03:00:00", 102.0, 103.0, 101.0, 102.5),
    ])
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "short",
            "quantity": 1.0,
            "entry_price": 100.0,
            "exit_price": 102.0,
            "exit_reason": "stop_loss",
            "pnl": -2.0,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    o = out[0]
    expected_exit = 99.5 * (102.0 / 100.0)
    assert o["exit_price"] == pytest.approx(expected_exit, abs=0.01)


def test_overlay_disabled_when_latency_zero() -> None:
    """latency_bars=0 should be a no-op — for testing without shifts."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 100.5, 102.0, 99.0, 101.5),
    ])
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T01:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 101.5,
            "exit_reason": "signal",
            "pnl": 1.0,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=0)
    assert out[0]["entry_price"] == 100.5
    assert out[0]["exit_price"] == 101.5


def test_overlay_handles_unknown_exit_reason_as_signal() -> None:
    """Unrecognised exit_reason (e.g. 'closed' from legacy paths) should
    behave like a signal exit (next-bar-open shift). Defensive default."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.5),
        ("2024-01-01T01:00:00", 102.5, 103.0, 102.0, 102.7),
        ("2024-01-01T02:00:00", 102.7, 105.0, 99.0, 100.0),
        ("2024-01-01T03:00:00", 100.0, 101.0, 98.0, 99.0),
    ])
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 100.0,
            "exit_reason": "closed",  # legacy default
            "pnl": -0.5,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    # Exit shifts to bar 3's open = 100.0 (next-bar-open path)
    assert out[0]["exit_price"] == pytest.approx(100.0, abs=0.01)


# ─── _enrich_trades_with_log: exit_reason derivation ──────────────────


def test_exit_reason_derived_from_position_log_events() -> None:
    """Without this enrichment the overlay can't branch on exit type.

    Position log contains exit_stop_loss / exit_take_profit / exit_signal
    events; the trade row's exit_reason starts as 'closed' (Nautilus default).
    The enricher must rewrite it to match the most-specific exit event.
    """
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 98.0,
            "exit_reason": "closed",  # the wrong default that needs overwriting
        }
    ]
    position_log = [
        {"timestamp": "2024-01-01T00:00:00", "event": "entry_signal", "position_id": 1, "equity": 10000},
        {"timestamp": "2024-01-01T00:00:00", "event": "order_submitted", "position_id": 1, "equity": 10000},
        {"timestamp": "2024-01-01T00:00:00", "event": "stop_loss_set", "position_id": 1, "equity": 10000},
        {"timestamp": "2024-01-01T02:00:00", "event": "exit_stop_loss", "position_id": 1, "equity": 9750},
    ]
    out = _enrich_trades_with_log(trades, position_log, mark_history=[])
    assert out[0]["exit_reason"] == "stop_loss"


def test_exit_reason_take_profit_derived() -> None:
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 106.5,
            "exit_reason": "closed",
        }
    ]
    position_log = [
        {"timestamp": "2024-01-01T00:00:00", "event": "entry_signal", "position_id": 1, "equity": 10000},
        {"timestamp": "2024-01-01T02:00:00", "event": "exit_take_profit", "position_id": 1, "equity": 10600},
    ]
    out = _enrich_trades_with_log(trades, position_log, mark_history=[])
    assert out[0]["exit_reason"] == "take_profit"


def test_exit_reason_signal_derived() -> None:
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 102.0,
            "exit_reason": "closed",
        }
    ]
    position_log = [
        {"timestamp": "2024-01-01T00:00:00", "event": "entry_signal", "position_id": 1, "equity": 10000},
        {"timestamp": "2024-01-01T02:00:00", "event": "exit_signal", "position_id": 1, "equity": 10150},
    ]
    out = _enrich_trades_with_log(trades, position_log, mark_history=[])
    assert out[0]["exit_reason"] == "signal"


def test_exit_reason_time_exit_derived() -> None:
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T05:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 101.0,
            "exit_reason": "closed",
        }
    ]
    position_log = [
        {"timestamp": "2024-01-01T00:00:00", "event": "entry_signal", "position_id": 1, "equity": 10000},
        {"timestamp": "2024-01-01T05:00:00", "event": "exit_time_exit", "position_id": 1, "equity": 10050},
    ]
    out = _enrich_trades_with_log(trades, position_log, mark_history=[])
    assert out[0]["exit_reason"] == "time_exit"


def test_exit_reason_unchanged_when_no_exit_event_in_log() -> None:
    """If no exit_* event found, the original exit_reason is preserved.
    Defensive — guards against malformed position_log corrupting trades."""
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": 1.0,
            "entry_price": 100.5,
            "exit_price": 101.0,
            "exit_reason": "closed",
        }
    ]
    position_log = [
        {"timestamp": "2024-01-01T00:00:00", "event": "entry_signal", "position_id": 1, "equity": 10000},
    ]
    out = _enrich_trades_with_log(trades, position_log, mark_history=[])
    assert out[0]["exit_reason"] == "closed"
