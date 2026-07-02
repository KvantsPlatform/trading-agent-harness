"""Interpret entry_diagnostic counters into a user-facing message.

When a backtest produces 0 trades the user has no way to tell whether
their strategy is too restrictive (the LLM authored a 20-bar breakout
+ volume filter that just never hit) or whether the platform compiled
the graph in a way that never reaches the entry-fire path.

The strategy module records exactly which `continue` in
`_check_entries` was taken; this module converts those counts into
plain English so the BacktestPanel can surface a clear diagnosis
instead of a blank zero.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ZeroTradeDiagnosis:
    """Result of `diagnose` — has a `category` for the UI to pick an
    icon/color, plus a `headline` for the banner and `detail` for the
    expandable explanation.

    Categories:
      - "no_trades_no_signal": the entry condition never fired. Strategy
        logic is too restrictive (or wired wrong upstream). Action:
        loosen the condition, check the AI's chain of logic.
      - "no_trades_warmup_only": every bar was consumed by indicator
        warmup — the signal logic never ran. Action: extend the date
        range or shorten the longest indicator period.
      - "no_trades_blocked": signal fired but every entry was blocked by
        sizing / instrument / quantization. Action: check size_pct,
        leverage, min position size.
      - "no_trades_all_rejected": signal fired and orders were submitted,
        but Nautilus rejected every one (typically margin / min-lot).
        Action: reduce sizing, drop leverage to 1, retry.
      - "trades_present": backtest produced trades — no diagnosis needed.
      - "trades_present_with_rejections": trades happened, but a non-
        trivial number of entry orders were also silently rejected.
        Surfaces execution-fidelity warnings the operator should know
        about.
      - "trades_present_with_exit_rejections": trades happened, and
        reduce-only exit/cleanup orders were rejected or denied. This is
        not the same as missed entries; it points at SL/TP/OCO sibling
        behaviour after a position already exists.
      - "no_diagnostic": engine didn't emit counters (older run).
    """
    category: str
    headline: str
    detail: str


_QTY_ZERO_REASON_DETAIL = {
    "no_sizing_node": "The strategy graph has no sizing node. Add a fixed-percentage / atr-based-sizing node.",
    "no_account": "The backtest venue had no account at sizing time — usually a backtest-engine init issue, retry.",
    "no_equity": "Portfolio equity reached 0 (or went negative) before this entry — earlier losses ate the capital.",
    "no_price": "The bar's close price was 0 or negative — corrupt OHLCV data for this asset/timeframe.",
    "atr_var_missing": "atr-based-sizing is wired but no ATR indicator feeds it. Connect an ATR node to the sizing input.",
    "atr_zero": "The ATR indicator is producing 0 — either still in warmup or input prices are flat.",
    "vol_var_missing": "volatility-target sizing is wired but no realised-volatility node feeds it. Connect one.",
    "vol_zero": "The realised volatility is 0 — either still in warmup or returns are constant.",
    "unknown_sizing_type": "The sizing node has a type the engine doesn't recognise. Use one from the catalog.",
}


def diagnose(metrics: dict[str, Any]) -> ZeroTradeDiagnosis:
    """Convert metrics['entry_diagnostic'] into a structured diagnosis.

    Safe to call on any metrics dict — returns a no-op category when
    the diagnostic field is missing or trades are present.

    Even when trades ARE present, surface execution-fidelity warnings:
    rejected/denied orders, exit-mix anomalies. A backtest with 100
    trades and 47 rejected orders is materially different from 100
    trades and 0 rejections, and the user can't tell from trade_count
    alone.
    """
    diag = metrics.get("entry_diagnostic")
    exit_diag = metrics.get("exit_diagnostic")
    trade_count = int(metrics.get("trade_count") or 0)
    rejected = int((diag or {}).get("rejected_orders") or 0) if isinstance(diag, dict) else 0
    denied = int((diag or {}).get("denied_orders") or 0) if isinstance(diag, dict) else 0
    exit_rejected = (
        int((exit_diag or {}).get("rejected_orders") or 0)
        if isinstance(exit_diag, dict)
        else 0
    )
    exit_denied = (
        int((exit_diag or {}).get("denied_orders") or 0)
        if isinstance(exit_diag, dict)
        else 0
    )

    if trade_count > 0:
        # Trades happened — but check for silent-drop anomalies. Rejections
        # mean Nautilus refused some entries (insufficient margin, qty
        # below min lot, etc.). Without this surface, the user sees
        # "trades_present" and assumes everything's fine while 30% of
        # signals silently went missing.
        if rejected + denied > 0:
            return ZeroTradeDiagnosis(
                category="trades_present_with_rejections",
                headline=(
                    f"{trade_count} trades executed, but "
                    f"{rejected + denied} order(s) rejected/denied"
                ),
                detail=(
                    f"Rejected by venue after submit: {rejected}\n"
                    f"Denied pre-submit (risk engine veto): {denied}\n\n"
                    "Common causes: notional > available margin (aggressive sizing), "
                    "quantity below the exchange's minimum lot size, or the position is "
                    "too small relative to fees. Reduce size_pct or check the order log."
                ),
            )
        if exit_rejected + exit_denied > 0:
            return ZeroTradeDiagnosis(
                category="trades_present_with_exit_rejections",
                headline=(
                    f"{trade_count} trades executed; "
                    f"{exit_rejected + exit_denied} exit order(s) rejected/denied"
                ),
                detail=(
                    f"Rejected exit/cleanup orders after submit: {exit_rejected}\n"
                    f"Denied exit/cleanup orders pre-submit: {exit_denied}\n\n"
                    "These are reduce-only stop-loss / take-profit / trailing-stop "
                    "orders, not missed entries. Common causes are stale sibling "
                    "exit orders after another exit already closed the position, "
                    "or a reduce-only exit whose quantity no longer matches the "
                    "open position. Check the position log for `exit_order_rejected` "
                    "or `exit_order_denied` before changing strategy sizing."
                ),
            )
        return ZeroTradeDiagnosis(
            category="trades_present",
            headline=f"{trade_count} trades executed",
            detail="",
        )

    if not isinstance(diag, dict):
        return ZeroTradeDiagnosis(
            category="no_diagnostic",
            headline="0 trades — diagnostic unavailable",
            detail="The backtest didn't emit entry-signal counters. Re-run the backtest after deploying the latest engine.",
        )

    bars_total = int(diag.get("bars_total") or 0)
    bars = int(diag.get("bars_seen") or 0)
    warmup = int(diag.get("warmup_bars") or max(0, bars_total - bars))
    fired = int(diag.get("signal_fired_total") or 0)
    per_node = diag.get("signal_fired_per_node") or {}
    attempts = int(diag.get("entry_attempts") or 0)
    blocked_already = int(diag.get("blocked_already_in_position") or 0)
    blocked_qty = int(diag.get("blocked_qty_zero") or 0)
    blocked_qty_reasons = diag.get("blocked_qty_zero_reasons") or {}
    blocked_instr = int(diag.get("blocked_instrument_missing") or 0)
    blocked_qdec = int(diag.get("blocked_quantity_decimal_zero") or 0)

    # Most-specific case first: ALL bars were warmup. The strategy can't
    # have fired a signal because indicators never produced a value.
    # Different fix (more data / shorter periods) than "signal too tight".
    if bars == 0 and warmup > 0:
        return ZeroTradeDiagnosis(
            category="no_trades_warmup_only",
            headline=f"Indicators never warmed up — all {warmup:,} bars consumed by warmup",
            detail=(
                f"Bars received: {bars_total:,}\n"
                f"Bars where signal logic ran: 0\n"
                f"Bars consumed by indicator warmup: {warmup:,}\n\n"
                "The data window is shorter than the longest indicator period. "
                "Typical causes:\n\n"
                "  • An EMA(200) on a 50-bar backtest\n"
                "  • A 30-day VWAP on a 1-week window\n"
                "  • An ATR / Stochastic with a period > available bars\n\n"
                "Action: either extend the start_date, or shorten the longest "
                "indicator period (drop the lookback in the inspector)."
            ),
        )

    # Silent-drop case: rejections happened AND no trades. The signal
    # fired and we tried to submit, but every order was rejected.
    if (rejected + denied) > 0 and (rejected + denied) >= max(1, fired // 2):
        return ZeroTradeDiagnosis(
            category="no_trades_all_rejected",
            headline=f"Signal fired {fired}× — every order was rejected ({rejected}) or denied ({denied})",
            detail=(
                "Kvants Backtester refused every order submission. The strategy submitted "
                "but the venue (or pre-trade risk engine) rejected each one.\n\n"
                "Most common cause: notional exceeds available margin. With "
                "fixed-percentage sizing, check that size_pct × leverage doesn't "
                "exceed the equity cap. With atr-based sizing, check that the "
                "ATR isn't producing a tiny stop-distance (which inflates "
                "notional via the risk-budget formula).\n\n"
                "Action: lower size_pct to 1-2%, or set leverage=1 and confirm "
                "the backtest still rejects."
            ),
        )

    if fired == 0:
        # The signal never evaluated True. This is the most common
        # failure mode for AI-authored HFT strategies: a too-restrictive
        # AND chain of filters that never co-occur on real data.
        return ZeroTradeDiagnosis(
            category="no_trades_no_signal",
            headline="Entry condition never fired",
            detail=(
                f"Over {bars:,} bars (post-warmup), the entry trigger evaluated True 0 times. "
                f"Total bars received: {bars_total:,} (warmup consumed {warmup:,}).\n\n"
                "The strategy's logic is too restrictive for this market — typical causes:\n\n"
                "  • Two indicators combined with AND that rarely co-occur\n"
                "  • A threshold the price never crosses (e.g. RSI > 95)\n"
                "  • A 'crosses_above' direction used on an indicator that's already above\n"
                "  • A volume filter set higher than the data ever hits\n\n"
                "Action: open AI Chat and ask it to loosen the entry condition, or check "
                "the Audit panel to see if any node is wired into a dead branch."
            ),
        )

    # Signal DID fire; something downstream blocked the entry on every
    # firing. Identify the dominant block reason for a precise message.
    block_reasons: list[tuple[int, str, str]] = [
        (blocked_qty, "sizing returned 0 quantity", _summarise_qty_zero(blocked_qty_reasons)),
        (blocked_instr, "instrument not in cache",
         "Kvants Backtester didn't have the instrument loaded — usually a data-feed timing issue, retry the backtest."),
        (blocked_qdec, "quantity rounded to 0",
         "The order quantity rounded to zero after applying the exchange's lot size. Increase size_pct."),
        (rejected + denied, "every order rejected/denied",
         "Kvants Backtester refused the order at submit time — usually insufficient margin or below-min-lot."),
        (blocked_already, "another entry was already open",
         "Each signal fired while a position was still open. The engine permits one position per "
         "instrument at a time — pyramiding / scaling-in is not supported regardless of what the "
         "graph specifies. Either reduce signal frequency or accept the single-position constraint."),
    ]
    block_reasons.sort(reverse=True)
    top_count, top_label, top_detail = block_reasons[0]

    per_node_summary = ", ".join(f"{nid}={c}" for nid, c in sorted(per_node.items())[:5])
    return ZeroTradeDiagnosis(
        category="no_trades_blocked",
        headline=f"Signal fired {fired}×, but {top_count} entries were blocked: {top_label}",
        detail=(
            f"Signal-fire breakdown: {per_node_summary}\n"
            f"Entry attempts (signal fired + position flat): {attempts}\n"
            f"Blocked: qty=0 ({blocked_qty}) · instrument-missing ({blocked_instr}) · "
            f"quantity-quantized-to-0 ({blocked_qdec}) · already-open ({blocked_already}) · "
            f"rejected ({rejected}) · denied ({denied})\n\n"
            f"Most likely cause: {top_detail}"
        ),
    )


def _summarise_qty_zero(reasons: dict[str, Any]) -> str:
    """Pick the dominant qty=0 sub-reason and emit its actionable detail.

    Without the per-reason breakdown the user only sees "sizing returned
    0" — five distinct fixes (add a sizing node, add an ATR feed, wait
    for warmup, etc.) collapsed into one. With this split they get the
    specific remediation.
    """
    if not isinstance(reasons, dict) or not reasons:
        # Older backtests didn't emit blocked_qty_zero_reasons — keep the
        # original message so the operator still gets the load-bearing
        # advice. The five typical causes were merged into one bucket.
        return (
            "The sizing node produced 0 quantity. Typical causes: "
            "size_pct is 0, leverage is 0, portfolio equity hit the cap, "
            "a wired ATR/volatility input is still in warmup, or the "
            "sizing-type isn't recognised by the engine. Re-run after "
            "deploying the latest engine to get the per-reason breakdown."
        )
    items = sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)
    top_reason, top_count = items[0]
    detail = _QTY_ZERO_REASON_DETAIL.get(top_reason, f"Unknown sizing reason: {top_reason}")
    breakdown = ", ".join(f"{k}={v}" for k, v in items[:5])
    return f"Most common qty=0 reason: {top_reason} ({top_count}×). {detail}\nBreakdown: {breakdown}"
