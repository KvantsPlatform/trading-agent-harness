"""System health invariant checks — surface engine-level bugs in the audit panel.

User request: "Can you imagine how many such bugs can be hidden? Can you
just start asking yourself such minute detailed questions and do an auditing
and start then deploy a common diagnosis logs in audit section so that you
can get the idea of everything which is wrong with the entire system so you
can fix it?"

This module runs a battery of invariant checks against the persisted
telemetry from the last backtest. Each check answers ONE specific minute-
detail question; together they form a system-wide health snapshot that
surfaces every category of bug we've found so far + a few we haven't.

Each `Finding` has a:
  * severity   — "critical" | "warning" | "info"
  * kind       — short stable tag the LLM / UI can switch on
  * title      — human one-liner (good for column display)
  * detail     — why this matters + how to interpret the numbers
  * evidence   — the specific counters / numbers that triggered it
  * fix_hint   — what to do about it (concrete, actionable)

Severity meanings (intentional):
  * critical = engine is producing wrong-by-design behaviour right now;
               trade results from this run are not trustworthy
  * warning  = a known footgun is observable; results are mostly trustworthy
               but the operator should know
  * info     = an observation, not a problem (e.g. "94% of bars were in
               a position — your hold time is high")

Why severity-rank vs. boolean OK/NOT-OK: when ~6 invariants fail at once
(common on a freshly-LLM-generated graph), the operator needs to know
which to look at FIRST. A single boolean would prioritise nothing.

The bug patterns each check covers:

  1. async-fill timing bugs (pending-fill, close-in-flight)
  2. silent-fallback bugs (formula errors → 0.0, manual-indicator skips)
  3. exit-pathway asymmetry (one bucket dominates)
  4. entry-side gate dominance (everything blocked at one gate)
  5. realism-overlay sanity (slippage, funding, liquidations applied)
  6. data-source fallback (intended exchange vs. served exchange)
  7. order rejection / denial counts
  8. equity-curve sanity (negative equity, gaps, NaN)
  9. trade pnl_pct outliers (>1000% = bug, not strategy)
  10. signal-fire counts (0 → strategy is dead)
  11. risk-rule activation (max-DD / max-exposure fired vs. configured)
  12. LLM-review approval rate (always-approve → node is non-functional)
  13. warmup-vs-eligible ratio (indicators starve the strategy)
  14. position log vs. trade count parity (lost trades)
  15. telemetry freshness (graph_hash drift)

Designed to be append-only — adding a new check should NEVER break an
existing one. Order in the output is by severity, then by `kind`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}


def _metric(telem: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Look up the first matching key across multiple telemetry shapes.

    The persisted telemetry shape (from `persist_backtest_telemetry`) is:
        { graph_hash, metrics_summary: {...}, entry_diagnostic: {...},
          exit_diagnostic: {...}, llm_review_diagnostic: {...},
          position_log_excerpt: [...], window_adjustment: {...} }

    But the in-memory `result.metrics` dict is flat:
        { trade_count, total_return_pct, fill_model, entry_diagnostic: {...}, ... }

    Earlier the checks only looked at `telemetry.get(key)` which silently
    missed values nested under `metrics_summary` (`fill_model`,
    `trade_count`, `data_source`, etc.) — producing false-positive findings
    like "fill_model is None (default is next_bar_open+1)" on runs that
    actually had next_bar_open+1.

    This helper walks (top-level → metrics → metrics_summary) in order
    and returns the first non-None match. Keys can be aliases — pass
    multiple to cover renames.
    """
    sources = (
        telem,
        telem.get("metrics") if isinstance(telem.get("metrics"), dict) else {},
        telem.get("metrics_summary") if isinstance(telem.get("metrics_summary"), dict) else {},
    )
    for key in keys:
        for src in sources:
            if isinstance(src, dict) and src.get(key) is not None:
                return src[key]
    return default


@dataclass(frozen=True)
class Finding:
    severity: str  # "critical" | "warning" | "info"
    kind: str  # stable tag the LLM / UI can switch on
    title: str  # human one-liner
    detail: str  # why this matters
    fix_hint: str  # concrete action
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "kind": self.kind,
            "title": self.title,
            "detail": self.detail,
            "fix_hint": self.fix_hint,
            "evidence": self.evidence,
        }


def compute_system_health(
    *,
    telemetry: dict[str, Any] | None,
    audit: dict[str, Any] | None = None,
    current_graph_hash: str | None = None,
) -> dict[str, Any]:
    """Run every invariant check; return severity-ranked findings.

    `telemetry` is the dict persisted by `persist_backtest_telemetry` —
    i.e. the JSON shape of `BacktestResult.metrics` plus a
    `position_log_excerpt` and a `graph_hash`. None when no backtest
    has run yet.

    `audit` is the structural audit output (data / params / wiring /
    live_engine_view). Used for cross-references (e.g. confirm the
    risk node the engine read matches the graph).

    `current_graph_hash` lets the check engine flag stale telemetry
    (graph edited since last backtest).
    """
    findings: list[Finding] = []

    # Always-on checks that don't require telemetry.
    if audit is not None:
        findings.extend(_check_audit_structural(audit))

    if telemetry is None:
        findings.append(
            Finding(
                severity="info",
                kind="no_backtest_run",
                title="No backtest has been run for this strategy",
                detail=(
                    "Without telemetry, the engine-level invariant checks "
                    "can't run. Run a backtest from the panel to populate "
                    "the system_health view."
                ),
                fix_hint="Click Run Backtest on this strategy.",
            )
        )
        return _finalize(findings)

    if current_graph_hash and telemetry.get("graph_hash"):
        if telemetry["graph_hash"] != current_graph_hash:
            findings.append(
                Finding(
                    severity="warning",
                    kind="telemetry_stale",
                    title="Telemetry is from a previous version of the graph",
                    detail=(
                        f"Graph has been edited since the last backtest "
                        f"(graph_hash now `{current_graph_hash[:8]}…`, "
                        f"telemetry hash `{telemetry['graph_hash'][:8]}…`). "
                        f"All invariant checks below run against the old "
                        f"data — results may not reflect current behaviour."
                    ),
                    fix_hint=(
                        "Run a fresh backtest. The system_health view will "
                        "re-evaluate against the current graph."
                    ),
                    evidence={
                        "current_graph_hash": current_graph_hash,
                        "telemetry_graph_hash": telemetry.get("graph_hash"),
                    },
                )
            )

    # Each sub-check receives the full telemetry dict and uses `_metric()`
    # to look up keys across both top-level (persisted shape) and `metrics`
    # (in-memory shape). The `metrics` alias preserves backward compat with
    # any caller that passes the flat in-memory dict directly.
    metrics = telemetry.get("metrics") or telemetry

    findings.extend(_check_close_in_flight_failsafe(telemetry))
    findings.extend(_check_pending_fill_window(telemetry))
    findings.extend(_check_exit_dominance(telemetry))
    findings.extend(_check_time_exit_but_sl_tp_would_have_fired(telemetry))
    findings.extend(_check_silent_fallbacks(telemetry))
    findings.extend(_check_signal_fired(telemetry))
    findings.extend(_check_entry_gates(telemetry))
    findings.extend(_check_orders_rejected_denied(telemetry))
    findings.extend(_check_data_source_fallback(telemetry))
    findings.extend(_check_warmup_ratio(telemetry))
    findings.extend(_check_in_position_ratio(telemetry))
    findings.extend(_check_realism_overlays(telemetry))
    findings.extend(_check_trade_pnl_outliers(telemetry))
    findings.extend(_check_equity_curve_sanity(telemetry))
    findings.extend(_check_liquidation_warning(telemetry))
    findings.extend(_check_llm_review_health(telemetry))
    findings.extend(_check_max_dd_engagement(telemetry))
    findings.extend(_check_position_log_parity(telemetry))

    return _finalize(findings)


# ─── Check 1: audit-structural invariants (no telemetry needed) ──────


def _check_audit_structural(audit: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    summary = audit.get("summary") or {}
    if summary.get("unreachable_nodes", 0) > 0:
        findings.append(
            Finding(
                severity="critical",
                kind="unreachable_nodes",
                title="Graph contains nodes with no path from a price-feed",
                detail=(
                    "These nodes never see live data — they're dead weight "
                    "and any signal they produce is computed from default "
                    "constants. Catches a common LLM mistake where it adds "
                    "an indicator but forgets to wire it to the feed."
                ),
                fix_hint="Wire each unreachable node to an upstream price-feed-rooted node, or delete it.",
                evidence={"count": summary["unreachable_nodes"]},
            )
        )
    if summary.get("orphan_nodes", 0) > 0:
        findings.append(
            Finding(
                severity="warning",
                kind="orphan_nodes",
                title="Graph contains nodes whose output is never consumed",
                detail=(
                    "Output goes nowhere — costs compute, contributes nothing. "
                    "Usually a sign the graph was edited but a stale node "
                    "wasn't removed."
                ),
                fix_hint="Wire each orphan's output into the downstream signal path, or delete the orphan.",
                evidence={"count": summary["orphan_nodes"]},
            )
        )
    return findings


# ─── Check 2: close-in-flight failsafe ─────────────────────────────────


def _check_close_in_flight_failsafe(telem: dict[str, Any]) -> list[Finding]:
    exit_diag = _metric(telem, "exit_diagnostic", default={}) or {}
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    timeout = int(exit_diag.get("close_in_flight_timeout") or 0)
    blocked = int(exit_diag.get("close_in_flight_blocked") or 0)
    entries = int(entry_diag.get("entries_submitted") or 0)
    findings: list[Finding] = []
    # Timeout is always critical if it ever fires — means a close didn't
    # confirm. (The deploy that produced the early false-positive on this
    # check has been fixed: on_order_filled no longer needs entry_side to
    # match for the close-fill to be recognised, so timeout=N where N is
    # the trade count is no longer possible from that bug.)
    if timeout > 0:
        findings.append(
            Finding(
                severity="critical",
                kind="close_fill_timeout",
                title=f"{timeout} close-fill timeout(s) — close order never confirmed",
                detail=(
                    "After _close_position() submitted a close order, the "
                    "fill event didn't arrive within 5 bars. The strategy "
                    "force-cleared its in-flight flag so trading could "
                    "continue, but the venue may still consider the position "
                    "open. In backtest this almost certainly means a Nautilus "
                    "event-ordering bug; in live it could mean a venue race."
                ),
                fix_hint=(
                    "Investigate the position_log around timeout events — "
                    "look for `order_filled` entries with side opposite "
                    "the entry. If absent, the close never filled."
                ),
                evidence={
                    "timeout_count": timeout,
                    "blocked_count": blocked,
                    "trades_in_run": entries,
                },
            )
        )
    elif blocked > 1:
        # 1 blocked call across many trades is noise (exit-signal fires
        # on the same bar a SL exit is in flight — rare alignment).
        # Worth surfacing as info only when it happens a few times.
        findings.append(
            Finding(
                severity="info",
                kind="close_in_flight_engaged",
                title=f"Double-close guard blocked {blocked} re-entry attempt(s)",
                detail=(
                    "The exit-signal branch tried to call _close_position "
                    "while a prior close was still in flight. The guard "
                    "absorbed the call (pre-guard, this would have produced "
                    "phantom exit-counter increments and possibly a duplicate "
                    "venue order). Not a bug; just confirms the fix is engaging."
                ),
                fix_hint="No action needed — the guard works as designed.",
                evidence={"blocked_count": blocked},
            )
        )
    return findings


# ─── Check 3: pending-fill state-preservation ──────────────────────────


def _check_pending_fill_window(telem: dict[str, Any]) -> list[Finding]:
    """Surface ABNORMAL pending-fill counts only.

    Every trade naturally has one bar between submit (`_open_position_id`
    set, fill not yet cached) and fill (cache catches up). On a healthy
    260-trade run, `pending_fill_state_preserved ≈ 260` — that's NORMAL,
    not bug-window activity. Pre-correction this check fired at any
    count > 0 and shouted "guard engaged 260 times" on a perfectly
    fine backtest. Now we only flag when the count is materially HIGHER
    than entries (≥ 1.5x), indicating multi-bar fill lag — a real bug
    window observable.
    """
    exit_diag = _metric(telem, "exit_diagnostic", default={}) or {}
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    preserved = int(exit_diag.get("pending_fill_state_preserved") or 0)
    entries = int(entry_diag.get("entries_submitted") or 0)
    if preserved == 0:
        return []
    # Normal lower bound: 1 pending-fill bar per entry. Anything within
    # 1.5x is the standard 1-bar-latency Nautilus pattern.
    if entries > 0 and preserved <= int(entries * 1.5):
        return []
    excess = preserved - entries
    return [
        Finding(
            severity="warning" if entries > 0 and preserved > entries * 3 else "info",
            kind="pending_fill_guard_engaged",
            title=(
                f"Pending-fill window observed {preserved} time(s) — "
                f"{excess} more than the 1-bar-per-entry baseline ({entries} entries)"
            ),
            detail=(
                "Nautilus's portfolio.is_flat() returned True while our "
                "_open_position_id was still set — i.e. the order was "
                "submitted but the fill hadn't cached yet. 1 bar of lag "
                "per entry is normal (next-bar-open fill model). Multi-bar "
                "lag suggests a real event-ordering issue worth checking — "
                "fill events may be backed up or dropped."
            ),
            fix_hint=(
                "If excess is small (<2× entries): likely a few entries "
                "filled 2 bars after submit due to indicator-recompute lag. "
                "If excess is large (>3× entries): inspect the position_log "
                "for entries with a multi-bar gap between order_submitted "
                "and order_filled."
            ),
            evidence={"preserved_count": preserved, "entries": entries, "excess": excess},
        )
    ]


# ─── Check 4: exit-pathway dominance (already in audit, mirrored here) ─


def _check_exit_dominance(telem: dict[str, Any]) -> list[Finding]:
    exit_diag = _metric(telem, "exit_diagnostic", default={}) or {}
    total = int(exit_diag.get("total") or 0)
    if total < 10:
        return []
    buckets = {
        k: int(exit_diag.get(k) or 0)
        for k in ("stop_loss", "take_profit", "signal", "time_exit", "max_dd")
    }
    dominant = max(buckets, key=lambda k: buckets[k])
    dominant_count = buckets[dominant]
    if dominant_count >= int(total * 0.9):
        pct = dominant_count * 100 // max(total, 1)
        return [
            Finding(
                severity="warning",
                kind="exit_pathway_dominates",
                title=(
                    f"{pct}% of exits ({dominant_count}/{total}) fired via "
                    f"{dominant.replace('_', '-')}"
                ),
                detail=(
                    "Other exit pathways are configured but rarely engaging. "
                    "On a real strategy you'd typically see SL+TP+signal "
                    "splitting 70-90% of exits with time-exit picking up the "
                    "tail. Near-100% on one pathway = either a calibration "
                    "issue (e.g. time-exit max_bars=2 leaves no room for "
                    "SL/TP) or a graph wiring problem (the dominant pathway "
                    "is the only one actually reachable)."
                ),
                fix_hint=(
                    "If time-exit dominates: extend max_bars or tighten "
                    "SL/TP distances. If SL dominates: SL distance may be "
                    "too tight for the timeframe's noise floor. If TP "
                    "dominates: TP may be too close to entry — letting "
                    "winners run further might compound."
                ),
                evidence={"buckets": buckets, "dominant": dominant, "total": total},
            )
        ]
    return []


# ─── Check 5: time-exit but SL/TP would have fired (regression guard) ─


def _check_time_exit_but_sl_tp_would_have_fired(telem: dict[str, Any]) -> list[Finding]:
    exit_diag = _metric(telem, "exit_diagnostic", default={}) or {}
    sl_ghost = int(exit_diag.get("time_exit_but_sl_would_have_fired") or 0)
    tp_ghost = int(exit_diag.get("time_exit_but_tp_would_have_fired") or 0)
    findings: list[Finding] = []
    if sl_ghost > 0:
        findings.append(
            Finding(
                severity="critical",
                kind="time_exit_masks_sl",
                title=f"Time-exit fired on {sl_ghost} bar(s) where SL would have triggered",
                detail=(
                    "On these bars, intra-bar low/high crossed the configured "
                    "stop level, but the engine recorded the exit as time-exit "
                    "anyway. This is the HFT V9 regression — either the "
                    "deployed binary doesn't have the exit-priority fix, or "
                    "the SL state was None at check-time (pending-fill window). "
                    "Trade results from this run undercount SL exits and "
                    "report wrong exit prices for the affected bars."
                ),
                fix_hint=(
                    "Verify the strategy.py deployed has both fixes: SL/TP "
                    "check at the top of _manage_position AND the pending-fill "
                    "state preservation in the is_flat() branch."
                ),
                evidence={"sl_ghost_count": sl_ghost, "tp_ghost_count": tp_ghost},
            )
        )
    if tp_ghost > 0:
        findings.append(
            Finding(
                severity="critical",
                kind="time_exit_masks_tp",
                title=f"Time-exit fired on {tp_ghost} bar(s) where TP would have triggered",
                detail=(
                    "Same pattern as SL but for take-profit. The bar's "
                    "high/low crossed the TP level but exit was logged as "
                    "time-exit. Trade results undercount TP exits."
                ),
                fix_hint="Same as `time_exit_masks_sl` — verify the engine binary.",
                evidence={"tp_ghost_count": tp_ghost},
            )
        )
    return findings


# ─── Check 6: silent fallbacks (formula errors, indicator skips) ──────


def _check_silent_fallbacks(telem: dict[str, Any]) -> list[Finding]:
    silent = _metric(telem, "silent_fallback_diagnostic", default={}) or {}
    findings: list[Finding] = []
    formula_errs = int(silent.get("formula_eval_errors") or 0)
    if formula_errs > 0:
        findings.append(
            Finding(
                severity="warning",
                kind="formula_eval_silent_failure",
                title=f"Formula node eval failed {formula_errs} time(s) — output silently set to 0.0",
                detail=(
                    "The formula node's eval() raised an exception (typo in "
                    "expression, undefined variable, division by zero, etc.) "
                    "and the engine wrote 0.0 as the result. 0.0 is a "
                    "legitimate value downstream so the failure produces "
                    "stable but wrong signals — the operator can't tell "
                    "from the output whether the formula is computing or "
                    "silently broken."
                ),
                fix_hint=(
                    "Open the formula node and verify the expression. "
                    "Common issues: typo'd variable name, integer-division "
                    "where float was expected, math.* function not in the "
                    "sandbox's allowlist."
                ),
                evidence={"formula_eval_errors": formula_errs},
            )
        )
    skip_total = int(silent.get("manual_indicator_skips_total") or 0)
    skip_breakdown = silent.get("manual_indicator_skips") or {}
    if skip_total > 0:
        # Only warn if a single node has >50% of bars in skip state — small
        # warmup skips at run start are normal.
        bars_total = int((_metric(telem, "entry_diagnostic", default={}) or {}).get("bars_total") or 0)
        worst_node, worst_count = max(skip_breakdown.items(), key=lambda kv: kv[1], default=(None, 0))
        if bars_total > 0 and worst_node and worst_count > bars_total // 2:
            findings.append(
                Finding(
                    severity="warning",
                    kind="manual_indicator_starved",
                    title=(
                        f"Manual indicator `{worst_node}` skipped "
                        f"{worst_count}/{bars_total} bars (insufficient history)"
                    ),
                    detail=(
                        "The indicator's bar-history window is longer than "
                        "the data range fetched. Downstream `_vars.get(...)` "
                        "reads 0.0 silently, so conditions evaluating the "
                        "indicator output get a constant 0.0 — typically "
                        "produces never-fires."
                    ),
                    fix_hint=(
                        "Either shorten the indicator's period/window param, "
                        "or extend the backtest data range so the indicator "
                        "can warm up."
                    ),
                    evidence={
                        "worst_node": worst_node,
                        "skip_count": worst_count,
                        "bars_total": bars_total,
                        "all_skips": skip_breakdown,
                    },
                )
            )
    return findings


# ─── Check 7: signal-fired = 0 → strategy is dead ──────────────────────


def _check_signal_fired(telem: dict[str, Any]) -> list[Finding]:
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    total_fired = int(entry_diag.get("signal_fired_total") or 0)
    bars_seen = int(entry_diag.get("bars_seen") or 0)
    if bars_seen > 50 and total_fired == 0:
        return [
            Finding(
                severity="critical",
                kind="zero_signal_fires",
                title="No entry signal fired across the whole backtest",
                detail=(
                    f"Engine evaluated {bars_seen} bars post-warmup and no "
                    f"entry signal ever triggered. Common causes: condition "
                    f"thresholds set outside the data's realised range, "
                    f"crossover indicators wired to flat (constant) inputs, "
                    f"logic-gate AND with permanently-false branches."
                ),
                fix_hint=(
                    "Open the signal node's upstream chain — verify each "
                    "condition by checking its inputs against the data's "
                    "realised range (e.g. RSI typically stays 30-70, so a "
                    "threshold of 90 fires rarely)."
                ),
                evidence={"bars_seen": bars_seen, "signal_fired_total": 0},
            )
        ]
    return []


# ─── Check 8: entry-side gate dominance ────────────────────────────────


def _check_entry_gates(telem: dict[str, Any]) -> list[Finding]:
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    fired = int(entry_diag.get("signal_fired_total") or 0)
    submitted = int(entry_diag.get("entries_submitted") or 0)
    if fired == 0 or fired == submitted:
        return []
    blocked = fired - submitted
    if blocked < 5:
        return []  # don't warn on small samples
    gates = {
        "already_in_position": int(entry_diag.get("blocked_already_in_position") or 0),
        "qty_zero": int(entry_diag.get("blocked_qty_zero") or 0),
        "instrument_missing": int(entry_diag.get("blocked_instrument_missing") or 0),
        "quantity_decimal_zero": int(entry_diag.get("blocked_quantity_decimal_zero") or 0),
        "max_dd_halt": int(entry_diag.get("blocked_max_dd") or 0),
    }
    dominant_gate, dominant_count = max(gates.items(), key=lambda kv: kv[1])
    if dominant_count >= int(blocked * 0.7) and dominant_gate != "already_in_position":
        # already_in_position is the expected gate (signals fire often
        # while we hold a position) — only flag the others.
        return [
            Finding(
                severity="warning",
                kind="entry_blocked_by_gate",
                title=(
                    f"{dominant_count}/{blocked} blocked entries hit gate "
                    f"`{dominant_gate}`"
                ),
                detail=(
                    "Signals fired but the entries didn't go through. The "
                    "dominant gate explains the gap. Each gate has a "
                    "different fix:\n"
                    "  qty_zero — sizing computed 0 (check the "
                    "qty_zero_reasons breakdown for which condition: "
                    "atr_var_missing, vol_zero, etc.)\n"
                    "  instrument_missing — Nautilus didn't have the "
                    "instrument in cache (timing race)\n"
                    "  quantity_decimal_zero — qty rounded to 0 after "
                    "exchange quantization (size too small for min lot)\n"
                    "  max_dd_halt — max-drawdown-limit halt_new_trades "
                    "action engaged"
                ),
                fix_hint=(
                    f"Address the `{dominant_gate}` cause. Detail above "
                    f"explains the specific fix for each gate."
                ),
                evidence={
                    "gates": gates,
                    "qty_zero_reasons": entry_diag.get("blocked_qty_zero_reasons") or {},
                    "fired": fired,
                    "submitted": submitted,
                    "blocked": blocked,
                },
            )
        ]
    return []


# ─── Check 9: rejected / denied orders ─────────────────────────────────


def _check_orders_rejected_denied(telem: dict[str, Any]) -> list[Finding]:
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    exit_diag = _metric(telem, "exit_diagnostic", default={}) or {}
    rej = int(entry_diag.get("rejected_orders") or 0)
    den = int(entry_diag.get("denied_orders") or 0)
    exit_rej = int(exit_diag.get("rejected_orders") or 0)
    exit_den = int(exit_diag.get("denied_orders") or 0)
    findings: list[Finding] = []
    if rej + den > 0:
        findings.append(Finding(
            severity="critical" if (rej + den) > 5 else "warning",
            kind="orders_rejected_or_denied",
            title=f"Kvants Backtester rejected/denied {rej + den} order(s) ({rej} rejected, {den} denied)",
            detail=(
                "Rejected = venue-side entry reject after submit (insufficient "
                "margin, qty below min-lot, etc.). Denied = pre-submit entry "
                "risk-engine veto (kill-switch, exposure cap). Each rejection "
                "means a signal fired but no entry trade happened."
            ),
            fix_hint=(
                "Check the position log for entries with `event=order_rejected` "
                "or `order_denied` — the `detail` field has the venue's "
                "reason string."
            ),
            evidence={"rejected": rej, "denied": den},
        ))
    if exit_rej + exit_den > 0:
        findings.append(Finding(
            severity="warning" if (exit_rej + exit_den) > 5 else "info",
            kind="exit_orders_rejected_or_denied",
            title=(
                "Kvants Backtester rejected/denied "
                f"{exit_rej + exit_den} exit order(s) "
                f"({exit_rej} rejected, {exit_den} denied)"
            ),
            detail=(
                "These were reduce-only stop-loss / take-profit / trailing-stop "
                "orders, not missed entries. They often indicate stale OCO "
                "siblings after another exit already closed the position, or a "
                "reduce-only quantity that no longer matches the open position."
            ),
            fix_hint=(
                "Check the position log for `exit_order_rejected` or "
                "`exit_order_denied`. If these cluster around filled SL/TP rows, "
                "treat them as exit-cleanup noise; if they occur while a position "
                "is still open, inspect exit sizing."
            ),
            evidence={"rejected": exit_rej, "denied": exit_den},
        ))
    return findings


# ─── Check 10: data-source fallback (intended vs served) ──────────────


def _check_data_source_fallback(telem: dict[str, Any]) -> list[Finding]:
    data_source = (_metric(telem, "data_source", default="") or "").lower()
    # Common shape: "ccxt_fallback_okx_from_binance" → user asked Binance, served OKX.
    if "fallback" in data_source:
        return [
            Finding(
                severity="info",
                kind="data_source_fallback",
                title=f"Data served from a fallback source: {data_source}",
                detail=(
                    "The intended exchange was unreachable (e.g. Render's "
                    "datacenter is geo-blocked from Binance/Bybit) so the "
                    "engine silently fell back to OKX. The OHLCV is real "
                    "but the venue's microstructure (spread, funding, "
                    "liquidity) differs from the original — your strategy "
                    "might behave differently when deployed on the intended "
                    "venue."
                ),
                fix_hint=(
                    "If parity matters, route the backtest through a "
                    "data-fetcher that proxies through the intended venue. "
                    "Otherwise this is informational."
                ),
                evidence={"data_source": data_source},
            )
        ]
    return []


# ─── Check 11: warmup-vs-eligible ratio ────────────────────────────────


def _check_warmup_ratio(telem: dict[str, Any]) -> list[Finding]:
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    bars_total = int(entry_diag.get("bars_total") or 0)
    bars_warmup = int(entry_diag.get("bars_warmup_only") or 0)
    if bars_total < 100 or bars_warmup == 0:
        return []
    pct = bars_warmup * 100 // bars_total
    if pct < 30:
        return []
    return [
        Finding(
            severity="warning" if pct > 60 else "info",
            kind="warmup_ratio_high",
            title=f"Indicators warming up consumed {pct}% of bars ({bars_warmup}/{bars_total})",
            detail=(
                "A high warmup ratio shrinks the eligible-bars window for "
                "_check_entries. If the strategy has long-period indicators "
                "(e.g. SMA 200) on a short data range, the first 200 bars "
                "produce no signals."
            ),
            fix_hint=(
                "Either extend the backtest data range, or shorten the "
                "longest-period indicator. Warmup ratio > 30% on a "
                "well-sized backtest usually means the data range is "
                "too short for the indicator setup."
            ),
            evidence={"bars_total": bars_total, "bars_warmup_only": bars_warmup, "pct": pct},
        )
    ]


# ─── Check 12: in-position ratio (hold-time analysis) ──────────────────


def _check_in_position_ratio(telem: dict[str, Any]) -> list[Finding]:
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    bars_total = int(entry_diag.get("bars_total") or 0)
    bars_in_pos = int(entry_diag.get("bars_in_position") or 0)
    if bars_total < 100 or bars_in_pos == 0:
        return []
    pct = bars_in_pos * 100 // bars_total
    if pct < 50:
        return []
    return [
        Finding(
            severity="info",
            kind="in_position_ratio_high",
            title=f"Strategy was in a position on {pct}% of bars",
            detail=(
                "Long hold times reduce capital turnover. If the average "
                "win is small, high turnover is required to compound — "
                "a strategy that holds 90% of bars needs a much higher "
                "edge per trade than one that holds 30%."
            ),
            fix_hint=(
                "If returns are low, consider tightening exit conditions "
                "(shorter time-exit, tighter TP) to free capital for the "
                "next signal."
            ),
            evidence={"bars_total": bars_total, "bars_in_position": bars_in_pos, "pct": pct},
        )
    ]


# ─── Check 13: realism overlays were actually applied ──────────────────


def _check_realism_overlays(telem: dict[str, Any]) -> list[Finding]:
    slippage = _metric(telem, "effective_slippage_bps")
    fill_model = _metric(telem, "fill_model")
    findings: list[Finding] = []
    # Distinguish "we don't know" (None — persistence didn't save it) from
    # "explicitly 0" (zero — a real misconfiguration). Pre-fix the check
    # fired `slippage_zero` on both, producing false positives on healthy
    # backtests run before `effective_slippage_bps` was added to the
    # persisted metrics_summary.
    if slippage is not None and float(slippage) <= 0:
        findings.append(
            Finding(
                severity="warning",
                kind="slippage_zero",
                title="Backtest ran with zero slippage",
                detail=(
                    "Slippage was either explicitly set to 0 or the "
                    "auto-bar-size-aware calculator returned 0. Real "
                    "market orders cross the spread; setting slippage to "
                    "0 systematically over-credits every trade. Typical "
                    "for 1m bars: 1-2 bps; for 4h bars: 5-15 bps."
                ),
                fix_hint=(
                    "Re-run with `slippage_bps_per_side` set to the venue's "
                    "typical taker spread. For a venue that quotes a 5 bp "
                    "spread, pass 2.5 (half-spread per side)."
                ),
                evidence={"slippage_bps": slippage},
            )
        )
    # Only flag fill_model when we have a value AND it's not one of the
    # safe defaults. `None` means persistence didn't capture it — silent
    # rather than crying "default" on every persisted run that pre-dated
    # the fill_model whitelist entry.
    if fill_model is not None and fill_model not in {"next_bar_open+1", "next_bar_open+2"}:
        findings.append(
            Finding(
                severity="info",
                kind="fill_model_not_default",
                title=f"Fill model is `{fill_model}` (default is next_bar_open+1)",
                detail=(
                    "If the model is bar-close, intra-bar fills are unrealistic "
                    "for live deployment. The current Nautilus path always "
                    "shifts to next-bar-open via the realism overlay — if "
                    "this label says otherwise, something bypassed the overlay."
                ),
                fix_hint="Confirm the overlay was applied in the backtest call path.",
                evidence={"fill_model": fill_model},
            )
        )
    return findings


# ─── Check 14: trade pnl_pct outliers ──────────────────────────────────


def _check_trade_pnl_outliers(telemetry: dict[str, Any]) -> list[Finding]:
    trades = telemetry.get("trades") or telemetry.get("trades_excerpt") or []
    if not trades:
        return []
    extreme: list[dict[str, Any]] = []
    for t in trades[:500]:  # cap to keep this fast
        try:
            pct = abs(float(t.get("pnl_pct") or 0))
            if pct > 1000:  # 1000% on a single trade = bug, not strategy
                extreme.append({"pnl_pct": pct, "entry_time": t.get("entry_time")})
        except Exception:
            continue
    if not extreme:
        return []
    return [
        Finding(
            severity="critical",
            kind="extreme_pnl_outliers",
            title=f"{len(extreme)} trade(s) reported |pnl_pct| > 1000%",
            detail=(
                "On a properly-sized strategy no single trade should "
                "swing equity by 10×. These are almost certainly the "
                "result of an entry-price or qty mis-computation "
                "(e.g. notional/price divide near zero, leverage applied "
                "twice, qty quantization rounded up massively)."
            ),
            fix_hint=(
                "Inspect the affected trades in the trade table. Check "
                "the position_log for the corresponding entry — the "
                "submitted qty and price should be sane."
            ),
            evidence={"count": len(extreme), "samples": extreme[:3]},
        )
    ]


# ─── Check 15: equity-curve sanity ─────────────────────────────────────


def _check_equity_curve_sanity(telemetry: dict[str, Any]) -> list[Finding]:
    eq = telemetry.get("equity_curve") or telemetry.get("equity_curve_excerpt") or []
    if not eq or len(eq) < 2:
        return []
    findings: list[Finding] = []
    negatives = 0
    nans = 0
    for pt in eq[:5000]:
        try:
            val = pt.get("equity")
            if val is None:
                nans += 1
                continue
            v = float(val)
            if v != v:  # NaN
                nans += 1
            elif v < 0:
                negatives += 1
        except Exception:
            nans += 1
    if negatives:
        findings.append(
            Finding(
                severity="critical",
                kind="equity_went_negative",
                title=f"Equity curve has {negatives} negative point(s)",
                detail=(
                    "Account balance can't be negative in real life — "
                    "the venue would have liquidated. This means the "
                    "backtest exceeded available margin and Nautilus "
                    "didn't enforce a margin call. Strategy results "
                    "from beyond the first negative point are not real."
                ),
                fix_hint=(
                    "Reduce leverage / size_pct. Add a max-exposure node "
                    "to cap notional. Check the liquidation summary — "
                    "if `would_have_liquidated: true`, the strategy "
                    "should have been forcibly closed."
                ),
                evidence={"negatives": negatives},
            )
        )
    if nans:
        findings.append(
            Finding(
                severity="warning",
                kind="equity_has_nan_points",
                title=f"Equity curve has {nans} NaN / null point(s)",
                detail=(
                    "Some equity samples failed to parse as a float. Usually "
                    "an account-reporting hiccup — not necessarily a strategy "
                    "issue, but the curve's max-drawdown calculation may be "
                    "wrong."
                ),
                fix_hint="If the NaN count is small, ignore. If pervasive, re-run.",
                evidence={"nan_count": nans},
            )
        )
    return findings


# ─── Check 16: liquidation warning ─────────────────────────────────────


def _check_liquidation_warning(telem: dict[str, Any]) -> list[Finding]:
    if not _metric(telem, "would_have_liquidated"):
        return []
    liq_count = _metric(telem, "liquidation_count", default=0)
    max_margin = float(_metric(telem, "max_margin_used_pct", default=0.0) or 0.0)
    return [
        Finding(
            severity="critical",
            kind="would_have_liquidated",
            title=f"{liq_count} trade(s) would have liquidated live",
            detail=(
                f"At max margin usage of {max_margin:.1f}%, at least one "
                "position consumed all available initial margin. On a live "
                "venue these positions would have been forcibly liquidated "
                "at a worse-than-market price; backtest treats them as "
                "normal exits, inflating performance."
            ),
            fix_hint=(
                "Lower leverage. The simplest fix is to set leverage=1 and "
                "re-run — any strategy that liquidates at leverage=1 has "
                "an actually-fatal sizing/SL bug, not a leverage problem."
            ),
            evidence={"liquidation_count": liq_count, "max_margin_used_pct": max_margin},
        )
    ]


# ─── Check 17: LLM-review approval rate ────────────────────────────────


def _check_llm_review_health(telem: dict[str, Any]) -> list[Finding]:
    diag = _metric(telem, "llm_review_diagnostic", default={}) or {}
    called = int(diag.get("called") or 0)
    if called < 5:
        return []
    approved = int(diag.get("approved") or 0)
    blocked = int(diag.get("blocked") or 0)
    modified = int(diag.get("modified") or 0)
    errored = int(diag.get("errored") or 0)
    findings: list[Finding] = []
    if approved == called:
        findings.append(
            Finding(
                severity="warning",
                kind="llm_review_always_approves",
                title=f"LLM-review approved all {called} entry decisions",
                detail=(
                    "If the review node is enabled, the operator presumably "
                    "wants some signal-rejection. Always-approve means the "
                    "node adds latency + cost without actually filtering. "
                    "Either the prompt isn't framed to identify bad entries, "
                    "or the entries the strategy generates are uniformly "
                    "sensible (which is also worth knowing)."
                ),
                fix_hint=(
                    "Review the llm-decision-review node's prompt — make "
                    "the rejection criteria explicit and ask for specific "
                    "block conditions. Or disable the node if it adds no value."
                ),
                evidence={"called": called, "approved": approved},
            )
        )
    if errored >= called // 2:
        findings.append(
            Finding(
                severity="critical",
                kind="llm_review_high_error_rate",
                title=f"LLM-review errored on {errored}/{called} calls",
                detail=(
                    "Errors fall back to approve-as-is so the strategy "
                    "still trades, but the safety net was non-functional. "
                    "Usually a BYOK config issue — API key invalid, model "
                    "not available, or rate-limited."
                ),
                fix_hint=(
                    "Check the BYOK setup in user settings; verify the "
                    "selected model exists; check the backtest router's "
                    "logs for the specific error."
                ),
                evidence={"called": called, "errored": errored},
            )
        )
    return findings


# ─── Check 18: max-DD / max-exposure engagement ────────────────────────


def _check_max_dd_engagement(telem: dict[str, Any]) -> list[Finding]:
    entry_diag = _metric(telem, "entry_diagnostic", default={}) or {}
    halted = int(entry_diag.get("blocked_max_dd") or 0)
    capped = int(entry_diag.get("blocked_max_exposure") or 0)
    findings: list[Finding] = []
    if halted > 0:
        findings.append(
            Finding(
                severity="info",
                kind="max_dd_engaged",
                title=f"Max-DD halt engaged — blocked {halted} entry attempt(s)",
                detail=(
                    "The max-drawdown-limit rule's halt_new_trades action "
                    "fired and prevented entries during the halt window. "
                    "Counter confirms the rule the LLM emitted is actually "
                    "being honoured by the engine (pre-fix this was silently "
                    "ignored)."
                ),
                fix_hint="No action — confirms the rule works.",
                evidence={"blocked_entries": halted},
            )
        )
    if capped > 0:
        findings.append(
            Finding(
                severity="info",
                kind="max_exposure_engaged",
                title=f"Max-exposure cap engaged — clipped {capped} entry size(s)",
                detail=(
                    "The max-exposure rule capped at least one entry's "
                    "notional. The entries still went through (capped at "
                    "the limit) so this is a working backstop, not a block."
                ),
                fix_hint="No action — confirms the rule works.",
                evidence={"capped_entries": capped},
            )
        )
    return findings


# ─── Check 19: position log vs trade count parity ─────────────────────


def _check_position_log_parity(telem: dict[str, Any]) -> list[Finding]:
    exit_diag = _metric(telem, "exit_diagnostic", default={}) or {}
    exit_total = int(exit_diag.get("total") or 0)
    # trade_count is in `metrics_summary` for persisted telemetry; in
    # `metrics` for in-memory shape. _metric handles both.
    trade_count = int(_metric(telem, "trade_count", default=0) or 0)
    if exit_total == 0 and trade_count == 0:
        return []
    # Persisted telemetry may have trade_count populated but exit_total=0
    # if the strategy ran BEFORE the exit-counter feature shipped. Avoid
    # firing a phantom drift warning by also bailing if exit_total is 0.
    if exit_total == 0:
        return []
    # Tolerance: one position might still be open at end → exit_total +1 = trade_count is also OK.
    diff = abs(exit_total - trade_count)
    if diff <= 1:
        return []
    return [
        Finding(
            severity="warning",
            kind="exit_count_vs_trade_count_drift",
            title=f"Engine exit-counter ({exit_total}) doesn't match trade count ({trade_count})",
            detail=(
                "Each exit pathway increments a counter; each Nautilus "
                "position-close generates a trade row. They should match "
                "(±1 for an open final position). A larger gap means "
                "either exits were lost (close_position failed silently) "
                "or double-counted (same exit hit multiple branches)."
            ),
            fix_hint=(
                "If exit_total > trade_count: an exit fired in the engine "
                "but Nautilus didn't record a close — investigate the "
                "position_log for that strategy. If trade_count > "
                "exit_total: trades closed via a path the engine doesn't "
                "increment (e.g. on_stop close_all_positions at run end)."
            ),
            evidence={"exit_total": exit_total, "trade_count": trade_count},
        )
    ]


# ─── Final ranking + summary ───────────────────────────────────────────


def _finalize(findings: list[Finding]) -> dict[str, Any]:
    findings_sorted = sorted(
        findings,
        key=lambda f: (SEVERITY_RANK.get(f.severity, 99), f.kind),
    )
    counts = {sev: 0 for sev in SEVERITY_RANK}
    for f in findings_sorted:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    return {
        "findings": [f.to_dict() for f in findings_sorted],
        "counts": counts,
        "overall_status": (
            "critical" if counts.get("critical", 0) > 0
            else "warning" if counts.get("warning", 0) > 0
            else "ok"
        ),
    }
