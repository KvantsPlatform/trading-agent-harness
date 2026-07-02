"""Pin the expanded zero-trade-diagnosis categories.

After the execution-fidelity audit, the diagnose() function gained four
new categories on top of the original three:
  * no_trades_warmup_only — indicators never warmed up
  * no_trades_all_rejected — every order was rejected/denied
  * trades_present_with_rejections — partial silent drops despite trades
  * trades_present_with_exit_rejections — exit/order-cleanup rejects are
    separated from missed entries
  * (still: no_trades_no_signal, no_trades_blocked, trades_present,
    no_diagnostic)

These tests pin the category routing so a future change to one branch
can't accidentally over-broaden or hide a silent-drop case.

Pure Python — no nautilus_trader required.
"""
from __future__ import annotations

from harness_core.engine.zero_trade_diagnosis import diagnose


def test_trades_present_with_no_rejections_returns_clean() -> None:
    """Backtest produced trades, no anomalies → clean category."""
    metrics = {
        "trade_count": 12,
        "entry_diagnostic": {
            "bars_total": 1000,
            "bars_seen": 950,
            "warmup_bars": 50,
            "signal_fired_total": 18,
            "signal_fired_per_node": {"sig_1": 18},
            "entry_attempts": 18,
            "blocked_already_in_position": 6,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 12,
            "rejected_orders": 0,
            "denied_orders": 0,
        },
    }
    result = diagnose(metrics)
    assert result.category == "trades_present"
    assert "12 trades" in result.headline


def test_trades_present_with_rejections_surfaces_silent_drops() -> None:
    """When the backtest succeeded BUT had rejections, surface the count.

    Without this category the user would see "12 trades executed" and
    have no idea that 8 entries were silently rejected by Nautilus.
    """
    metrics = {
        "trade_count": 12,
        "entry_diagnostic": {
            "bars_total": 1000,
            "bars_seen": 950,
            "signal_fired_total": 20,
            "signal_fired_per_node": {"sig_1": 20},
            "entry_attempts": 20,
            "blocked_already_in_position": 0,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 20,
            "rejected_orders": 6,
            "denied_orders": 2,
        },
    }
    result = diagnose(metrics)
    assert result.category == "trades_present_with_rejections"
    assert "12 trades" in result.headline
    assert "8 order" in result.headline or "8" in result.headline
    assert "Rejected" in result.detail
    assert "Denied" in result.detail


def test_trades_present_with_only_exit_rejections_is_not_entry_silent_drop() -> None:
    """Exit/cleanup rejects should not be reported as missed entries.

    HFT brackets often submit reduce-only SL/TP siblings. After one exit closes
    the position, the other sibling can be rejected or become stale; that should
    be visible, but not mixed into the entry rejection count.
    """
    metrics = {
        "trade_count": 12,
        "entry_diagnostic": {
            "bars_total": 1000,
            "bars_seen": 950,
            "signal_fired_total": 20,
            "signal_fired_per_node": {"sig_1": 20},
            "entry_attempts": 20,
            "blocked_already_in_position": 0,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 12,
            "rejected_orders": 0,
            "denied_orders": 0,
        },
        "exit_diagnostic": {
            "stop_loss": 7,
            "take_profit": 5,
            "signal": 0,
            "time_exit": 0,
            "other": 0,
            "total": 12,
            "rejected_orders": 9,
            "denied_orders": 1,
        },
    }
    result = diagnose(metrics)
    assert result.category == "trades_present_with_exit_rejections"
    assert "exit order" in result.headline
    assert "not missed entries" in result.detail


def test_warmup_only_distinguished_from_no_signal() -> None:
    """When ALL bars were warmup, bars_seen=0 — different fix from
    'signal too tight'. The new category gives extend-date-range advice
    instead of loosen-condition advice.
    """
    metrics = {
        "trade_count": 0,
        "entry_diagnostic": {
            "bars_total": 50,
            "bars_seen": 0,
            "warmup_bars": 50,
            "signal_fired_total": 0,
            "signal_fired_per_node": {},
            "entry_attempts": 0,
            "blocked_already_in_position": 0,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 0,
            "rejected_orders": 0,
            "denied_orders": 0,
        },
    }
    result = diagnose(metrics)
    assert result.category == "no_trades_warmup_only"
    assert "warmup" in result.headline.lower() or "warmup" in result.detail.lower()
    assert "extend the start_date" in result.detail or "shorten" in result.detail


def test_all_rejected_surfaces_when_signals_did_fire() -> None:
    """Signal fired and we submitted orders, but Nautilus rejected every
    one. Without this category the user sees 'no_trades_blocked' with
    a generic message; with it they get specific advice on sizing/margin.
    """
    metrics = {
        "trade_count": 0,
        "entry_diagnostic": {
            "bars_total": 500,
            "bars_seen": 450,
            "signal_fired_total": 15,
            "signal_fired_per_node": {"sig_1": 15},
            "entry_attempts": 15,
            "blocked_already_in_position": 0,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 15,
            "rejected_orders": 12,
            "denied_orders": 3,
        },
    }
    result = diagnose(metrics)
    assert result.category == "no_trades_all_rejected"
    assert "rejected" in result.headline.lower() or "denied" in result.headline.lower()
    assert "margin" in result.detail.lower() or "size_pct" in result.detail


def test_no_signal_still_reported_when_no_rejections() -> None:
    """The base case: bars seen, no signal fired, no rejections → the
    original 'condition never fired' category still routes correctly."""
    metrics = {
        "trade_count": 0,
        "entry_diagnostic": {
            "bars_total": 1000,
            "bars_seen": 950,
            "signal_fired_total": 0,
            "signal_fired_per_node": {},
            "entry_attempts": 0,
            "blocked_already_in_position": 0,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 0,
            "rejected_orders": 0,
            "denied_orders": 0,
        },
    }
    result = diagnose(metrics)
    assert result.category == "no_trades_no_signal"
    assert "never fired" in result.headline.lower() or "0 times" in result.detail


def test_qty_zero_with_atr_missing_surfaces_specific_remediation() -> None:
    """The new blocked_qty_zero_reasons map should propagate the exact
    sub-reason. Generic 'sizing returned 0' was 5 different fixes
    collapsed into one — surface the specific one."""
    metrics = {
        "trade_count": 0,
        "entry_diagnostic": {
            "bars_total": 1000,
            "bars_seen": 950,
            "signal_fired_total": 25,
            "signal_fired_per_node": {"sig_1": 25},
            "entry_attempts": 25,
            "blocked_already_in_position": 0,
            "blocked_qty_zero": 25,
            "blocked_qty_zero_reasons": {"atr_var_missing": 25},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 0,
            "rejected_orders": 0,
            "denied_orders": 0,
        },
    }
    result = diagnose(metrics)
    assert result.category == "no_trades_blocked"
    # The specific advice must show up — not the generic "sizing returned 0"
    assert "atr_var_missing" in result.detail or "ATR" in result.detail


def test_pyramiding_block_text_now_clarifies_one_position_constraint() -> None:
    """Finding 7: clarify that concurrent-position blocking is a hard
    engine constraint, not a config knob. Users were assuming they could
    'fix' the pyramiding block via the graph."""
    metrics = {
        "trade_count": 0,
        "entry_diagnostic": {
            "bars_total": 1000,
            "bars_seen": 950,
            "signal_fired_total": 50,
            "signal_fired_per_node": {"sig_1": 50},
            "entry_attempts": 50,
            "blocked_already_in_position": 50,
            "blocked_qty_zero": 0,
            "blocked_qty_zero_reasons": {},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "entries_submitted": 0,
            "rejected_orders": 0,
            "denied_orders": 0,
        },
    }
    result = diagnose(metrics)
    assert result.category == "no_trades_blocked"
    # New phrasing: explicit that it's a hard engine constraint
    assert "single-position" in result.detail or "one position" in result.detail.lower() or "not supported" in result.detail.lower()


def test_no_diagnostic_when_metrics_missing() -> None:
    """Backward-compat: older runs without entry_diagnostic should not
    crash, should return the explicit no_diagnostic category."""
    result = diagnose({"trade_count": 0})
    assert result.category == "no_diagnostic"


def test_handles_completely_empty_metrics() -> None:
    """The diagnose function must be robust to malformed input —
    callers may pass a partial dict from older versions."""
    result = diagnose({})
    assert result.category in {"no_diagnostic", "no_trades_no_signal"}
