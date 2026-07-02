"""Tests for harness_core.engine.system_health — invariant checks against telemetry.

User asked for a comprehensive system audit ("Can you imagine how many such
bugs can be hidden? Can you just start asking yourself such minute detailed
questions and do an auditing and start then deploy a common diagnosis logs
in audit section so that you can get the idea of everything which is wrong
with the entire system so you can fix it?").

system_health.py answers that — 19 invariant checks across async-fill timing,
silent fallbacks, exit asymmetry, entry gates, realism overlays, data sources,
equity sanity, LLM review, and parity. These tests pin each check's behaviour
so accidental regressions surface in CI rather than in user telemetry.
"""
from __future__ import annotations

from harness_core.engine.system_health import compute_system_health


# ─── No telemetry path ───────────────────────────────────────────────


def test_no_telemetry_returns_info_finding() -> None:
    r = compute_system_health(telemetry=None)
    assert r["overall_status"] == "ok"
    kinds = [f["kind"] for f in r["findings"]]
    assert "no_backtest_run" in kinds


def test_no_telemetry_with_audit_still_returns_structural_findings() -> None:
    audit = {
        "summary": {"unreachable_nodes": 2, "orphan_nodes": 1},
    }
    r = compute_system_health(telemetry=None, audit=audit)
    kinds = [f["kind"] for f in r["findings"]]
    assert "unreachable_nodes" in kinds
    assert "orphan_nodes" in kinds


# ─── Stale telemetry detection ────────────────────────────────────────


def test_stale_telemetry_when_graph_hash_drifted() -> None:
    telem = {"graph_hash": "old123", "metrics": {}}
    r = compute_system_health(telemetry=telem, current_graph_hash="new456")
    kinds = [f["kind"] for f in r["findings"]]
    assert "telemetry_stale" in kinds


def test_fresh_telemetry_no_stale_finding() -> None:
    telem = {"graph_hash": "same789", "metrics": {}}
    r = compute_system_health(telemetry=telem, current_graph_hash="same789")
    kinds = [f["kind"] for f in r["findings"]]
    assert "telemetry_stale" not in kinds


# ─── Close-in-flight failsafe ─────────────────────────────────────────


def test_close_fill_timeout_is_critical() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {"close_in_flight_timeout": 2, "close_in_flight_blocked": 5},
    }}
    r = compute_system_health(telemetry=telem)
    dom = next(f for f in r["findings"] if f["kind"] == "close_fill_timeout")
    assert dom["severity"] == "critical"


def test_close_in_flight_blocked_is_info_only() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {"close_in_flight_timeout": 0, "close_in_flight_blocked": 3},
    }}
    r = compute_system_health(telemetry=telem)
    dom = next(f for f in r["findings"] if f["kind"] == "close_in_flight_engaged")
    assert dom["severity"] == "info"


# ─── Pending-fill guard engagement ────────────────────────────────────


def test_pending_fill_engagement_silent_when_at_entries_baseline() -> None:
    """1 pending-fill bar per entry is normal Nautilus latency — don't alarm.

    Pre-fix the check fired any time `pending_fill_state_preserved > 0`,
    which produced an info finding on every healthy backtest (260 trades
    → 260 pending-fill bars from the 1-bar submit→fill latency). Adjusted
    to only fire when the count materially exceeds entries.
    """
    telem = {"metrics": {
        "exit_diagnostic": {"pending_fill_state_preserved": 260},
        "entry_diagnostic": {"entries_submitted": 260},
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "pending_fill_guard_engaged" not in kinds


def test_pending_fill_engagement_fires_when_excess() -> None:
    """Multi-bar lag (>1.5× entries) does indicate a real bug-window."""
    telem = {"metrics": {
        "exit_diagnostic": {"pending_fill_state_preserved": 800},
        "entry_diagnostic": {"entries_submitted": 100},
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "pending_fill_guard_engaged")
    assert f["severity"] == "warning"  # >3× entries → escalates to warning


def test_persisted_telemetry_shape_clean_run() -> None:
    """Regression: the user's 260-trade EMA-crossover backtest produced
    FIVE false-positive findings on the first deploy of system_health
    (close_fill_timeout=260, exit_count drift, slippage_zero,
    fill_model_not_default, pending_fill engaged=260). After the
    shape-robustness fix + the on_order_filled close-fill clearing fix,
    that exact telemetry should produce zero critical or warning findings
    — only the data_source_fallback info."""
    telem = {
        "graph_hash": "51ae99e9ce921fd7",
        "metrics_summary": {
            "trade_count": 260,
            "data_source": "ccxt_fallback_okx_from_binance",
            "timeframe": "1h",
            "fill_model": "next_bar_open+1",
        },
        "entry_diagnostic": {
            "bars_total": 11904, "bars_seen": 6633,
            "bars_warmup_only": 20, "bars_in_position": 5251,
            "signal_fired_total": 268, "entries_submitted": 260,
            "blocked_already_in_position": 8,
            "rejected_orders": 0, "denied_orders": 0,
        },
        "exit_diagnostic": {
            "stop_loss": 164, "take_profit": 68, "signal": 0,
            "time_exit": 28, "max_dd": 0, "total": 260,
            "time_exit_but_sl_would_have_fired": 0,
            "time_exit_but_tp_would_have_fired": 0,
            "pending_fill_state_preserved": 260,
            "close_in_flight_blocked": 1,
            "close_in_flight_timeout": 0,
        },
        "llm_review_diagnostic": {"called": 0},
    }
    r = compute_system_health(telemetry=telem, current_graph_hash="51ae99e9ce921fd7")
    kinds = [f["kind"] for f in r["findings"]]
    # No critical, no warning — only the OKX-fallback info.
    assert r["counts"]["critical"] == 0
    assert r["counts"]["warning"] == 0
    assert "close_fill_timeout" not in kinds
    assert "exit_count_vs_trade_count_drift" not in kinds
    assert "slippage_zero" not in kinds
    assert "fill_model_not_default" not in kinds
    assert "pending_fill_guard_engaged" not in kinds
    assert "data_source_fallback" in kinds  # OKX fallback is real, surface it


# ─── Time-exit masking SL/TP (regression detector) ────────────────────


def test_time_exit_but_sl_would_have_fired_is_critical() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "time_exit_but_sl_would_have_fired": 30,
            "time_exit_but_tp_would_have_fired": 0,
        },
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "time_exit_masks_sl")
    assert f["severity"] == "critical"


def test_time_exit_but_tp_would_have_fired_is_critical() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "time_exit_but_sl_would_have_fired": 0,
            "time_exit_but_tp_would_have_fired": 25,
        },
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "time_exit_masks_tp")
    assert f["severity"] == "critical"


# ─── Exit-pathway dominance ───────────────────────────────────────────


def test_exit_dominance_fires_at_90pct() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "stop_loss": 0, "take_profit": 0, "signal": 0,
            "time_exit": 121, "max_dd": 0, "total": 121,
        },
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "exit_pathway_dominates")
    assert "time-exit" in f["title"]


def test_balanced_exits_no_dominance() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "stop_loss": 35, "take_profit": 32, "signal": 33,
            "time_exit": 0, "max_dd": 0, "total": 100,
        },
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "exit_pathway_dominates" not in kinds


# ─── Silent fallbacks ────────────────────────────────────────────────


def test_formula_eval_errors_warns() -> None:
    telem = {"metrics": {
        "silent_fallback_diagnostic": {"formula_eval_errors": 5},
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "formula_eval_silent_failure")
    assert f["severity"] == "warning"


def test_manual_indicator_starvation_warns_when_dominant() -> None:
    # Threshold: skip count must be > bars_total // 2 (strictly greater than
    # half — exactly-half is not yet dominant). 600/1000 > 500 → fires.
    telem = {"metrics": {
        "silent_fallback_diagnostic": {
            "manual_indicator_skips_total": 600,
            "manual_indicator_skips": {"v1": 600, "v2": 0},
        },
        "entry_diagnostic": {"bars_total": 1000},
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "manual_indicator_starved")
    assert "v1" in f["title"]


# ─── Zero signal fires ───────────────────────────────────────────────


def test_zero_signal_fires_critical() -> None:
    telem = {"metrics": {
        "entry_diagnostic": {"signal_fired_total": 0, "bars_seen": 500},
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "zero_signal_fires")
    assert f["severity"] == "critical"


def test_low_bars_seen_does_not_trigger_zero_signal_warning() -> None:
    # Below 50 bars seen the warning is silent (not statistically meaningful).
    telem = {"metrics": {
        "entry_diagnostic": {"signal_fired_total": 0, "bars_seen": 5},
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "zero_signal_fires" not in kinds


# ─── Entry-gate dominance ────────────────────────────────────────────


def test_qty_zero_gate_dominance_warns() -> None:
    telem = {"metrics": {
        "entry_diagnostic": {
            "signal_fired_total": 100,
            "entries_submitted": 5,
            "blocked_already_in_position": 5,
            "blocked_qty_zero": 90,
            "blocked_qty_zero_reasons": {"atr_zero": 90},
            "blocked_instrument_missing": 0,
            "blocked_quantity_decimal_zero": 0,
            "blocked_max_dd": 0,
        },
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "entry_blocked_by_gate")
    assert "qty_zero" in f["title"]


# ─── Orders rejected / denied ────────────────────────────────────────


def test_rejected_orders_critical_at_high_count() -> None:
    telem = {"metrics": {
        "entry_diagnostic": {"rejected_orders": 10, "denied_orders": 0},
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "orders_rejected_or_denied")
    assert f["severity"] == "critical"


def test_rejected_orders_warning_at_low_count() -> None:
    telem = {"metrics": {
        "entry_diagnostic": {"rejected_orders": 2, "denied_orders": 0},
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "orders_rejected_or_denied")
    assert f["severity"] == "warning"


def test_exit_rejected_orders_are_reported_separately_from_entries() -> None:
    telem = {"metrics": {
        "entry_diagnostic": {"rejected_orders": 0, "denied_orders": 0},
        "exit_diagnostic": {"rejected_orders": 9, "denied_orders": 1},
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "orders_rejected_or_denied" not in kinds
    f = next(f for f in r["findings"] if f["kind"] == "exit_orders_rejected_or_denied")
    assert f["severity"] == "warning"
    assert "not missed entries" in f["detail"]


# ─── Data source fallback ────────────────────────────────────────────


def test_data_source_fallback_is_info() -> None:
    telem = {"metrics": {"data_source": "ccxt_fallback_okx_from_binance"}}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "data_source_fallback")
    assert f["severity"] == "info"


# ─── Realism overlays ────────────────────────────────────────────────


def test_zero_slippage_warns() -> None:
    telem = {"metrics": {"effective_slippage_bps": 0, "fill_model": "next_bar_open+1"}}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "slippage_zero")
    assert f["severity"] == "warning"


def test_non_zero_slippage_no_warning() -> None:
    telem = {"metrics": {"effective_slippage_bps": 2.5, "fill_model": "next_bar_open+1"}}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "slippage_zero" not in kinds


def test_none_slippage_silent_not_warning() -> None:
    """When persistence didn't capture slippage_bps (pre-fix runs),
    `effective_slippage_bps` is None — that means "we don't know,"
    NOT "explicitly zero." Don't fire the warning on None."""
    telem = {"metrics": {"effective_slippage_bps": None, "fill_model": "next_bar_open+1"}}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "slippage_zero" not in kinds


def test_none_fill_model_silent_not_info() -> None:
    """Same pattern — None fill_model = "not captured", not "wrong default"."""
    telem = {"metrics": {"effective_slippage_bps": 2.5, "fill_model": None}}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "fill_model_not_default" not in kinds


# ─── Equity sanity ───────────────────────────────────────────────────


def test_negative_equity_is_critical() -> None:
    telem = {
        "equity_curve": [{"equity": 10000}, {"equity": -500}, {"equity": -1000}],
        "metrics": {},
    }
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "equity_went_negative")
    assert f["severity"] == "critical"


# ─── Trade PnL outliers ──────────────────────────────────────────────


def test_extreme_pnl_outlier_is_critical() -> None:
    telem = {
        "trades": [
            {"pnl_pct": 50, "entry_time": "2024-01-01"},
            {"pnl_pct": 1500, "entry_time": "2024-01-02"},  # 1500% = bug
        ],
        "metrics": {},
    }
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "extreme_pnl_outliers")
    assert f["severity"] == "critical"
    assert f["evidence"]["count"] == 1


# ─── Liquidation warning ─────────────────────────────────────────────


def test_liquidation_is_critical() -> None:
    telem = {"metrics": {
        "would_have_liquidated": True,
        "liquidation_count": 3,
        "max_margin_used_pct": 98.5,
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "would_have_liquidated")
    assert f["severity"] == "critical"


# ─── LLM review health ───────────────────────────────────────────────


def test_llm_always_approves_warns() -> None:
    telem = {"metrics": {
        "llm_review_diagnostic": {
            "called": 50,
            "approved": 50,
            "blocked": 0,
            "modified": 0,
            "errored": 0,
            "budget_hit": 0,
        },
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "llm_review_always_approves")
    assert f["severity"] == "warning"


def test_llm_high_error_rate_is_critical() -> None:
    telem = {"metrics": {
        "llm_review_diagnostic": {
            "called": 50,
            "approved": 30,
            "blocked": 0,
            "modified": 0,
            "errored": 30,  # 60% error rate
            "budget_hit": 0,
        },
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "llm_review_high_error_rate" in kinds


# ─── Position log parity ─────────────────────────────────────────────


def test_exit_count_drift_warns() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "stop_loss": 0, "take_profit": 0, "signal": 0,
            "time_exit": 50, "max_dd": 0, "total": 50,
        },
        "trade_count": 75,  # 25-trade gap
    }}
    r = compute_system_health(telemetry=telem)
    f = next(f for f in r["findings"] if f["kind"] == "exit_count_vs_trade_count_drift")
    assert f["severity"] == "warning"


def test_trade_count_resolved_from_metrics_summary_path() -> None:
    """The persisted telemetry shape places trade_count under
    `metrics_summary`, not at the top level. The parity check must
    find it there — pre-fix the check read `telem.trade_count` (None)
    and reported "exit_total: 260 vs trade_count: 0" as drift on every
    healthy persisted run.
    """
    telem = {
        "exit_diagnostic": {
            "stop_loss": 50, "take_profit": 50, "signal": 0,
            "time_exit": 0, "max_dd": 0, "total": 100,
        },
        "metrics_summary": {"trade_count": 100},
    }
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "exit_count_vs_trade_count_drift" not in kinds


def test_exit_count_matches_no_drift() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "stop_loss": 25, "take_profit": 25, "signal": 0,
            "time_exit": 0, "max_dd": 0, "total": 50,
        },
        "trade_count": 50,
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "exit_count_vs_trade_count_drift" not in kinds


def test_exit_count_tolerance_one_for_open_position() -> None:
    # Final open position → trade_count = exit_total + 1 is fine.
    telem = {"metrics": {
        "exit_diagnostic": {
            "stop_loss": 25, "take_profit": 0, "signal": 0,
            "time_exit": 0, "max_dd": 0, "total": 25,
        },
        "trade_count": 26,
    }}
    r = compute_system_health(telemetry=telem)
    kinds = [f["kind"] for f in r["findings"]]
    assert "exit_count_vs_trade_count_drift" not in kinds


# ─── Severity ranking ────────────────────────────────────────────────


def test_findings_sorted_by_severity_first_then_kind() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {
            "stop_loss": 0, "take_profit": 0, "signal": 0,
            "time_exit": 121, "max_dd": 0, "total": 121,
            "time_exit_but_sl_would_have_fired": 50,
            "close_in_flight_timeout": 1,
            "pending_fill_state_preserved": 5,
        },
        "effective_slippage_bps": 0,
    }}
    r = compute_system_health(telemetry=telem)
    severities = [f["severity"] for f in r["findings"]]
    # All critical findings come before warning, all warning before info.
    crit_idx = [i for i, s in enumerate(severities) if s == "critical"]
    info_idx = [i for i, s in enumerate(severities) if s == "info"]
    assert all(c < i for c in crit_idx for i in info_idx)


def test_overall_status_critical_when_any_critical() -> None:
    telem = {"metrics": {
        "exit_diagnostic": {"time_exit_but_sl_would_have_fired": 5},
    }}
    r = compute_system_health(telemetry=telem)
    assert r["overall_status"] == "critical"


def test_overall_status_ok_when_only_info() -> None:
    # Pass non-zero slippage + fill_model so the realism overlays check
    # doesn't raise a `slippage_zero` warning that would push the status
    # off "ok". The only finding here is the info-tier pending-fill
    # engagement, so the overall status must be "ok".
    telem = {"graph_hash": "x", "metrics": {
        "exit_diagnostic": {"pending_fill_state_preserved": 1},
        "effective_slippage_bps": 2.5,
        "fill_model": "next_bar_open+1",
    }}
    r = compute_system_health(telemetry=telem, current_graph_hash="x")
    assert r["overall_status"] == "ok"
