from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

import logging
import math
import numpy as np
import pandas as pd

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import FillModel, LatencyModel
from nautilus_trader.config import LoggingConfig
from nautilus_trader.core.datetime import dt_to_unix_nanos
from nautilus_trader.model.currencies import USDC, USDT
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money, Price, Quantity

from harness_core.compiler.compiler import CompiledStrategy
from harness_core.engine.data_loader import TIMEFRAME_MINUTES, load_ohlcv, parse_iso, bar_spec_from_timeframe
from harness_core.engine.fees import BASE_MAKER_FEE, BASE_TAKER_FEE
from harness_core.engine.instruments import asset_to_instrument_id, make_perpetual_instrument
from harness_core.engine.strategy import (
    CompiledKvantsStrategy,
    CompiledKvantsStrategyConfig,
    ir_to_json,
)
from harness_core.brain.regime import detect_regime


@dataclass
class BacktestResult:
    status: str
    metrics: dict[str, Any] = field(default_factory=dict)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    monthly_returns: list[dict[str, Any]] = field(default_factory=list)
    validation_gate: dict[str, Any] = field(default_factory=dict)
    position_log: list[dict[str, Any]] = field(default_factory=list)
    mark_history: list[dict[str, Any]] = field(default_factory=list)
    benchmark_curve: list[dict[str, Any]] = field(default_factory=list)
    # Per-feed bar counts, keyed by the price-feed node id. Phase 1 of the
    # Pine importer pipeline introduces multi-feed strategies (e.g. a 5m
    # entry signal with a 1h trend filter); this field surfaces how many
    # bars the engine loaded for each declared feed so callers can spot
    # data shortfalls. Empty for single-feed strategies until populated.
    feed_bar_counts: dict[str, int] = field(default_factory=dict)
    # Per-custom-node execution stats (Task 14.2). Keyed by node id;
    # each entry carries `bars_evaluated` and a `failures` breakdown
    # (exception-type → count). Empty when the graph has no pine-custom
    # nodes. Surfaced in the audit panel for the user to see whether
    # the imported Pine snippet actually ran every bar.
    custom_node_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: str | None = None
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        from dataclasses import asdict

        return asdict(self)


def _df_to_nautilus_bars(
    df: pd.DataFrame,
    bar_type: BarType,
    price_precision: int,
    size_precision: int,
) -> list[Bar]:
    bars: list[Bar] = []
    for ts, row in df.iterrows():
        ns = dt_to_unix_nanos(ts)
        bars.append(
            Bar(
                bar_type=bar_type,
                open=Price(float(row["open"]), price_precision),
                high=Price(float(row["high"]), price_precision),
                low=Price(float(row["low"]), price_precision),
                close=Price(float(row["close"]), price_precision),
                volume=Quantity(float(row["volume"]), size_precision),
                ts_event=ns,
                ts_init=ns,
            )
        )
    return bars


def _apply_slippage_to_trades(
    trades: list[dict[str, Any]], slippage_bps_per_side: float,
) -> list[dict[str, Any]]:
    """Deduct round-trip slippage from each trade's PnL.

    Nautilus's bar-close fill model is optimistic — real markets cross the spread.
    We charge `slippage_bps_per_side` on entry AND exit (2× round trip) and
    recompute pnl + pnl_pct with the new effective fill prices.

    Net effect:
      long:  entry_price_eff = entry_price * (1 + s),  exit_price_eff = exit_price * (1 - s)
      short: entry_price_eff = entry_price * (1 - s),  exit_price_eff = exit_price * (1 + s)
    where s = slippage_bps / 10_000.
    """
    if slippage_bps_per_side <= 0:
        return trades
    s = slippage_bps_per_side / 10_000.0
    out: list[dict[str, Any]] = []
    for t in trades:
        entry = float(t.get("entry_price") or 0)
        exit_ = float(t.get("exit_price") or 0)
        qty = float(t.get("quantity") or 0)
        direction = (t.get("direction") or "").lower()
        if entry <= 0 or qty <= 0 or direction not in {"long", "short"}:
            out.append(t)
            continue
        # The incoming pnl is NET of any fees already preserved by upstream
        # overlays (next-bar-open). Recomputing from the slipped prices yields
        # a GROSS price-delta, so recover the embedded fee as gross_orig - pnl
        # on the (pre-slippage) prices and re-subtract it — otherwise this
        # stage would silently strip the commission back out.
        incoming_pnl = float(t.get("pnl") or 0)
        if direction == "long":
            entry_eff = entry * (1 + s)
            exit_eff = exit_ * (1 - s) if exit_ > 0 else exit_
            if exit_ > 0:
                fee = (exit_ - entry) * qty - incoming_pnl
                new_pnl = (exit_eff - entry_eff) * qty - fee
            else:
                new_pnl = incoming_pnl - 2 * s * entry * qty
        else:
            entry_eff = entry * (1 - s)
            exit_eff = exit_ * (1 + s) if exit_ > 0 else exit_
            if exit_ > 0:
                fee = (entry - exit_) * qty - incoming_pnl
                new_pnl = (entry_eff - exit_eff) * qty - fee
            else:
                new_pnl = incoming_pnl - 2 * s * entry * qty
        notional = max(entry * qty, 1e-9)
        slippage_cost_usd = round(2 * s * notional, 4)
        out.append({
            **t,
            "entry_price_pre_slip": entry,
            "exit_price_pre_slip": exit_,
            "entry_price": round(entry_eff, 8),
            "exit_price": round(exit_eff, 8) if exit_ > 0 else exit_,
            "pnl": round(new_pnl, 4),
            "pnl_pct": round(new_pnl / notional * 100, 3),
            "slippage_cost_usd": slippage_cost_usd,
        })
    return out


def _apply_next_bar_open_fill(
    trades: list[dict[str, Any]], df: pd.DataFrame, latency_bars: int = 1,
) -> list[dict[str, Any]]:
    """Replace bar-close fills with next-bar-open fills (with optional latency).

    Why: Nautilus fills market orders submitted at bar close at the *close* price.
    Reality: signal generates at close → order routes to exchange → fills at the
    next bar's open (or later under congestion). On 1m bars the difference is tiny;
    on 4h+ this typically swings 30–80 bps per fill — material vs. typical edges.

    `latency_bars=1` shifts the fill by one bar (next-bar-open), `=2` by two, etc.
    Pass `0` to disable.

    **Exit-side asymmetry (finding 3 in the execution-fidelity audit):**
    Stop-loss and take-profit exits fire *intra-bar* the moment the price
    touches the level — they do NOT wait for the next bar's open. Naïvely
    shifting their exit price to next-bar-open systematically over-credits
    the trader (on gap-up after a long-SL, the stop was already filled at
    the level; the next bar's higher open didn't happen yet for that
    position). For SL/TP exits we instead re-anchor the exit to the
    shifted entry while preserving the original distance ratio — that
    keeps the configured SL/TP percentage exact.

    Signal-exits keep the latency shift (they fire at bar close, fill at
    next bar's open — same as entries).
    """
    if latency_bars <= 0 or df is None or df.empty or not isinstance(df.index, pd.DatetimeIndex):
        return trades

    out: list[dict[str, Any]] = []
    for t in trades:
        entry_ts_str = t.get("entry_time", "")
        exit_ts_str = t.get("exit_time", "")
        direction = (t.get("direction") or "").lower()
        qty = float(t.get("quantity") or 0)
        exit_reason = (t.get("exit_reason") or "").lower()
        if direction not in {"long", "short"} or qty <= 0:
            out.append(t)
            continue

        original_entry = float(t.get("entry_price") or 0)
        original_exit = float(t.get("exit_price") or 0)
        entry_eff = original_entry
        exit_eff = original_exit

        # Shift entry to next-bar-open.
        try:
            if entry_ts_str:
                entry_ts = pd.Timestamp(entry_ts_str)
                if entry_ts.tzinfo is None:
                    entry_ts = entry_ts.tz_localize("UTC")
                idx = df.index.searchsorted(entry_ts) + latency_bars
                if 0 < idx < len(df):
                    entry_eff = float(df.iloc[idx]["open"])
        except Exception:
            pass

        # Shift exit — but only if it was a signal-driven exit. SL/TP exits
        # fired intra-bar at the configured level; preserving the SL/TP
        # *distance* from the (shifted) entry is the faithful reproduction.
        if exit_reason in {"stop_loss", "take_profit"} and original_entry > 0 and original_exit > 0:
            # Maintain the same proportional distance from the shifted entry.
            # e.g. 2% long SL: original_exit/original_entry = 0.98 → exit_eff
            #      stays 2% below entry_eff regardless of how entry moved.
            ratio = original_exit / original_entry
            exit_eff = entry_eff * ratio
        else:
            try:
                if exit_ts_str:
                    exit_ts = pd.Timestamp(exit_ts_str)
                    if exit_ts.tzinfo is None:
                        exit_ts = exit_ts.tz_localize("UTC")
                    idx = df.index.searchsorted(exit_ts) + latency_bars
                    if 0 < idx < len(df):
                        exit_eff = float(df.iloc[idx]["open"])
            except Exception:
                pass

        # Preserve the commission Nautilus already charged. The incoming pnl
        # is NET of fees (Nautilus's realized_pnl subtracts each fill's
        # commission), but recomputing from the shifted prices yields a GROSS
        # price-delta. Recover the per-trade fee as gross_orig - pnl on the
        # ORIGINAL prices, then re-subtract it so the commission rides through.
        incoming_pnl = float(t.get("pnl") or 0)
        if direction == "long":
            if exit_eff > 0:
                gross_orig = (original_exit - original_entry) * qty
                fee = gross_orig - incoming_pnl
                new_pnl = (exit_eff - entry_eff) * qty - fee
            else:
                new_pnl = incoming_pnl
        else:
            if exit_eff > 0:
                gross_orig = (original_entry - original_exit) * qty
                fee = gross_orig - incoming_pnl
                new_pnl = (entry_eff - exit_eff) * qty - fee
            else:
                new_pnl = incoming_pnl
        notional = max(entry_eff * qty, 1e-9)
        out.append({
            **t,
            "entry_price_pre_lat": original_entry,
            "exit_price_pre_lat": original_exit,
            "entry_price": round(entry_eff, 8),
            "exit_price": round(exit_eff, 8) if exit_eff > 0 else exit_eff,
            "pnl": round(new_pnl, 4),
            "pnl_pct": round(new_pnl / notional * 100, 3),
            "fill_model": (
                f"next_bar_open+{latency_bars}_signal/entry"
                if exit_reason not in {"stop_loss", "take_profit"}
                else f"next_bar_open+{latency_bars}_entry+sl_tp_at_level"
            ),
        })
    return out


def _apply_funding_to_trades(
    trades: list[dict[str, Any]],
    df: pd.DataFrame,
    *,
    timeframe: str,
    funding_interval_hours: float,
    avg_funding_rate_per_interval: float = 0.0001,  # 1 bp per interval (typical)
) -> list[dict[str, Any]]:
    """Charge funding pro-rata for the bars each position is held.

    Real perp funding accrues continuously between intervals. Bar-aware accrual:
        bar_minutes = TIMEFRAME_MINUTES[tf]
        bar_funding_rate = (bar_minutes / (funding_interval_hours * 60)) * avg_rate
        per_bar_cost = position_notional * bar_funding_rate

    Sign: longs pay positive funding (typical bull market), shorts collect it.
    `avg_funding_rate_per_interval` defaults to 1 bp ≈ historical median for BTC perps.
    Caller can override via the engine to model bear markets (negative funding).

    Notes / limitations:
      - Uses average rate, not the historical funding curve. Real backtests should
        load actual funding history per-asset; that's a follow-up.
      - We charge longs only (the dominant case). For full fidelity, sign by
        position direction using actual funding sign per bar.
    """
    if df is None or df.empty or funding_interval_hours <= 0 or avg_funding_rate_per_interval <= 0:
        return trades
    bar_minutes = TIMEFRAME_MINUTES.get(timeframe)
    if not bar_minutes:
        return trades
    bars_per_interval = (funding_interval_hours * 60) / bar_minutes
    if bars_per_interval <= 0:
        return trades

    out: list[dict[str, Any]] = []
    for t in trades:
        bars_held = int(t.get("bars_held") or 0)
        notional = float(t.get("entry_price") or 0) * float(t.get("quantity") or 0)
        direction = (t.get("direction") or "").lower()
        if bars_held <= 0 or notional <= 0:
            out.append(t)
            continue
        intervals_held = bars_held / bars_per_interval
        # Longs pay funding when rate is positive (typical bull); short collects.
        sign = 1 if direction == "long" else -1
        funding_cost = sign * notional * avg_funding_rate_per_interval * intervals_held
        new_pnl = float(t.get("pnl") or 0) - funding_cost
        out.append({
            **t,
            "funding_cost_usd": round(funding_cost, 4),
            "pnl": round(new_pnl, 4),
            "pnl_pct": round(new_pnl / max(notional, 1e-9) * 100, 3),
        })
    return out


def _detect_liquidations(
    trades: list[dict[str, Any]],
    df: pd.DataFrame,
    *,
    initial_capital: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Walk each trade's bar window and check if it would have been liquidated.

    Liquidation rule (simplified isolated-margin model):
      initial_margin_pct = 1 / leverage
      maintenance_margin_pct ≈ 0.5 * initial_margin_pct (typical CEX rule)
      adverse_move_pct = (entry_price - bar_low) / entry_price for longs
                         (bar_high - entry_price) / entry_price for shorts
      liquidated when adverse_move_pct >= initial_margin_pct - maintenance_margin_pct

    Real venues use a continuous mark-price that's smoother than bar low/high,
    so this is a *worst-case* check — biased toward false positives. Useful as
    a "you skated very close to liquidation" warning.

    Returns (annotated_trades, summary_dict) where summary has:
      liquidation_count, max_margin_used_pct, would_have_liquidated, events[]
    """
    events: list[dict[str, Any]] = []
    max_margin_used_pct = 0.0
    out: list[dict[str, Any]] = []

    for t in trades:
        leverage = float(t.get("leverage") or 1.0)
        if leverage <= 0:
            out.append(t)
            continue
        initial_margin_pct = 1.0 / leverage
        liq_threshold_pct = initial_margin_pct * 0.5  # 50% MM buffer ≈ typical
        entry_price = float(t.get("entry_price") or 0)
        direction = (t.get("direction") or "").lower()
        entry_ts = t.get("entry_time", "")
        exit_ts = t.get("exit_time", "")

        if entry_price <= 0 or direction not in {"long", "short"} or not entry_ts:
            out.append(t)
            continue

        try:
            entry_ix = df.index.searchsorted(pd.Timestamp(entry_ts).tz_localize("UTC") if pd.Timestamp(entry_ts).tzinfo is None else pd.Timestamp(entry_ts))
            exit_ix = df.index.searchsorted(pd.Timestamp(exit_ts).tz_localize("UTC") if exit_ts and pd.Timestamp(exit_ts).tzinfo is None else (pd.Timestamp(exit_ts) if exit_ts else df.index[-1]))
        except Exception:
            out.append(t)
            continue

        if entry_ix >= len(df):
            out.append(t)
            continue
        exit_ix = min(exit_ix, len(df) - 1)
        window = df.iloc[entry_ix:exit_ix + 1]
        if window.empty:
            out.append(t)
            continue

        if direction == "long":
            worst_low = float(window["low"].min())
            worst_adverse = (entry_price - worst_low) / entry_price
        else:
            worst_high = float(window["high"].max())
            worst_adverse = (worst_high - entry_price) / entry_price

        margin_used_pct = worst_adverse / initial_margin_pct * 100  # 0..100+ where 100 = burned all initial margin
        max_margin_used_pct = max(max_margin_used_pct, margin_used_pct)

        liquidated = worst_adverse >= (initial_margin_pct - liq_threshold_pct)
        if liquidated:
            events.append({
                "position_id": t.get("position_id"),
                "entry_time": entry_ts,
                "direction": direction,
                "entry_price": entry_price,
                "worst_adverse_pct": round(worst_adverse * 100, 2),
                "initial_margin_pct": round(initial_margin_pct * 100, 2),
                "leverage": leverage,
            })

        out.append({
            **t,
            "max_adverse_pct_intrabar": round(worst_adverse * 100, 3),
            "margin_used_pct": round(margin_used_pct, 2),
            "would_have_liquidated": liquidated,
        })

    summary = {
        "liquidation_count": len(events),
        "would_have_liquidated": len(events) > 0,
        "max_margin_used_pct": round(max_margin_used_pct, 2),
        "liquidation_events": events[:20],  # cap for payload size
    }
    return out, summary


def _add_intrabar_drawdown(
    equity_curve: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    df: pd.DataFrame,
    initial_capital: float,
) -> tuple[list[dict[str, Any]], float]:
    """Augment the equity curve with intra-bar low equity points so the visible
    max drawdown matches what the user actually experienced live.

    Without this, the equity curve is end-of-bar only — a long position that dropped
    20% intra-bar then closed +1% on the bar shows no drawdown, even though a real
    trader watching the screen saw a -20% mark-to-market.

    For each open-position bar in the OHLCV df we compute:
        intrabar_low_equity = pre-bar equity + pnl_at_bar_low_for_open_position

    Returns (augmented_equity_curve, max_drawdown_pct_intrabar).
    """
    if not equity_curve or df is None or df.empty:
        return equity_curve, 0.0

    # Build position-active windows: (start_ts, end_ts, direction, qty, entry_price)
    windows: list[tuple[pd.Timestamp, pd.Timestamp, str, float, float]] = []
    for t in trades:
        try:
            ets = pd.Timestamp(t["entry_time"])
            xts = pd.Timestamp(t["exit_time"]) if t.get("exit_time") else df.index[-1]
            if ets.tzinfo is None: ets = ets.tz_localize("UTC")
            if xts.tzinfo is None: xts = xts.tz_localize("UTC")
            qty = float(t.get("quantity") or 0)
            entry = float(t.get("entry_price") or 0)
            direction = (t.get("direction") or "").lower()
            if qty > 0 and entry > 0 and direction in {"long", "short"}:
                windows.append((ets, xts, direction, qty, entry))
        except Exception:
            continue

    augmented: list[dict[str, Any]] = []
    cumulative_intrabar_min: float = float("inf")
    peak_close: float = initial_capital
    peak_intrabar: float = initial_capital
    max_dd_intrabar = 0.0

    # Index equity_curve by ts string for quick lookup
    eq_by_ts = {p["timestamp"][:19]: p for p in equity_curve}

    # Walk df; each bar emits the close-equity point + an intrabar-low point
    last_close_equity = initial_capital
    for ts, row in df.iterrows():
        ts_key = ts.isoformat()[:19]
        # find close equity for this bar (Nautilus reports daily-ish; interpolate)
        close_eq = eq_by_ts.get(ts_key, {}).get("equity", last_close_equity)
        # Capture the PRIOR bar's close equity before overwriting the carry —
        # the intra-bar low must anchor adverse MTM to *pre-bar* equity, not to
        # this bar's post-close equity (which already books realized PnL for a
        # trade that closed this bar, double-counting it).
        prev_eq = last_close_equity
        last_close_equity = close_eq

        # Compute worst-case intra-bar equity given any open positions at this bar
        intrabar_eq = close_eq
        for (s, e, direction, qty, entry) in windows:
            if not (s <= ts <= e):
                continue
            bar_low = float(row["low"])
            bar_high = float(row["high"])
            adverse_price = bar_low if direction == "long" else bar_high
            unrealized_at_adverse = (adverse_price - entry) * qty if direction == "long" else (entry - adverse_price) * qty
            # Apply this position's worst case to the PRE-bar equity, additively.
            # (Crude — assumes positions don't overlap. For our 1-position-at-a-time
            # strategies this holds.)
            intrabar_eq = min(intrabar_eq, prev_eq + unrealized_at_adverse)

        peak_close = max(peak_close, close_eq)
        peak_intrabar = max(peak_intrabar, close_eq, intrabar_eq)
        cumulative_intrabar_min = min(cumulative_intrabar_min, intrabar_eq)
        dd_intrabar = (peak_intrabar - intrabar_eq) / peak_intrabar * 100 if peak_intrabar > 0 else 0
        max_dd_intrabar = max(max_dd_intrabar, dd_intrabar)

        augmented.append({
            "timestamp": ts.isoformat(),
            "equity": round(close_eq, 4),
            "equity_intrabar_low": round(intrabar_eq, 4),
            "drawdown_pct": round((peak_close - close_eq) / peak_close * 100, 4) if peak_close > 0 else 0,
            "drawdown_pct_intrabar": round(dd_intrabar, 4),
        })

    return augmented, round(max_dd_intrabar, 3)


def _recompute_pnl_metrics(
    metrics: dict[str, Any], trades: list[dict[str, Any]], initial_capital: float,
) -> dict[str, Any]:
    """After slippage adjustment the aggregate metrics are stale — refresh totals.

    Also surfaces *utilization* metrics so the user can see whether the equity
    curve is flat because the strategy has no edge, or because position sizing
    is so conservative it never moves the needle. Without these, "2% sizing on
    $10k capital" looks identical to "no edge" — a usability trap.
    """
    if not trades:
        return metrics
    total_slip = sum(float(t.get("slippage_cost_usd") or 0) for t in trades)
    new_total_pnl = sum(float(t.get("pnl") or 0) for t in trades)
    final_eq = initial_capital + new_total_pnl
    wins = [t for t in trades if (t.get("pnl") or 0) > 0]
    losses = [t for t in trades if (t.get("pnl") or 0) <= 0]

    # Utilization: how much of the available capital is actually in the market.
    # avg_notional_pct < 5% → sizing is the reason the equity curve is flat.
    notionals = [
        float(t.get("entry_price") or 0) * float(t.get("quantity") or 0)
        for t in trades
    ]
    avg_notional = (sum(notionals) / len(notionals)) if notionals else 0.0
    max_notional = max(notionals) if notionals else 0.0
    leverages = [float(t.get("leverage") or 1) for t in trades]
    avg_leverage = (sum(leverages) / len(leverages)) if leverages else 1.0

    # Profit factor must be refreshed from the OVERLAID pnls — the overlays
    # (next-bar-open, slippage, funding) can flip marginal winners into losers,
    # so the pre-overlay value computed in _compute_metrics is stale and would
    # disagree with the win_rate / avg_win / avg_loss recomputed alongside it.
    gross_win = sum(float(t.get("pnl") or 0) for t in wins)
    gross_loss = abs(sum(float(t.get("pnl") or 0) for t in losses))
    profit_factor = round(gross_win / gross_loss, 3) if gross_loss > 0 else None

    return {
        **metrics,
        "total_return_pct": round((final_eq / initial_capital - 1) * 100, 3),
        "final_equity": round(final_eq, 2),
        "total_slippage_cost_usd": round(total_slip, 2),
        "win_rate": round(len(wins) / len(trades) * 100, 2) if trades else 0,
        "avg_win": round(sum(t.get("pnl", 0) for t in wins) / len(wins), 2) if wins else 0,
        "avg_loss": round(sum(abs(t.get("pnl", 0)) for t in losses) / len(losses), 2) if losses else 0,
        "profit_factor": profit_factor,
        # Utilization — flagged so the UI can warn "your sizing makes the curve flat".
        "avg_notional_usd": round(avg_notional, 2),
        "avg_notional_pct_of_equity": round(avg_notional / initial_capital * 100, 2) if initial_capital > 0 else 0,
        "max_notional_usd": round(max_notional, 2),
        "avg_leverage": round(avg_leverage, 2),
    }


def _venue_funding_interval_hours(exchange: str) -> float:
    """Funding interval per venue. HL pays hourly, most CEX every 8h."""
    return {
        "hyperliquid": 1.0,
        "lighter": 1.0,
        "bybit": 8.0,
        "binance": 8.0,
        "okx": 8.0,
        "kucoinfutures": 8.0,
        "aster": 8.0,
    }.get(exchange.lower(), 8.0)


def _bar_size_aware_slippage_bps(timeframe: str) -> float:
    """Slippage scales with bar size because intra-bar range scales with time.

    Calibration (rough, from observed BTCUSDT spread + slippage data):
      1m   → 1.5 bps    (tight intra-bar range, but the cross-spread dominates)
      5m   → 2.0 bps
      15m  → 3.0 bps
      30m  → 4.0 bps
      1h   → 5.0 bps
      4h   → 8.0 bps
      1d   → 12.0 bps   (wide intra-bar range; close-to-close fill is optimistic)

    Formula: 1.5 + 0.6 * sqrt(minutes). Crosses-bar drift dominates above 30m.
    Caller can still override by passing an explicit slippage_bps.
    """
    minutes = TIMEFRAME_MINUTES.get(timeframe, 60)
    return round(1.5 + 0.6 * math.sqrt(minutes), 2)


def _risk_metrics_from_trades(
    trades: list[dict[str, Any]],
    initial_capital: float,
    span_days: float,
) -> dict[str, float]:
    """Risk-adjusted metrics from the POST-overlay trade PnLs.

    Fixes two validation-gate defects:
      * CRITICAL-5 — Sharpe was annualized with a hardcoded √252 on a per-FILL
        equity curve (one point per account event, not per day), overstating it
        ~2-3x on a short sample. Here the equity curve is per-TRADE and the
        annualization factor is the actual trades-per-year from the backtest
        span. The per-trade Sharpe and that factor are returned so the gate's
        confidence interval can annualize consistently (instead of mixing an
        annualized Sharpe with a per-trade n).
      * CRITICAL-6 — these used to be the raw Nautilus-fill numbers computed
        BEFORE the slippage/funding/liquidation overlays. Recomputing from the
        overlaid ``trades`` makes the gate read post-cost risk.
    """
    out = {
        "sharpe_ratio": 0.0, "sortino_ratio": 0.0, "max_drawdown_pct": 0.0,
        "sharpe_per_trade": 0.0, "sharpe_ann_factor": 1.0,
    }
    pnls = [float(t.get("pnl", 0) or 0) for t in trades]
    if len(pnls) < 2 or initial_capital <= 0:
        return out
    equity = initial_capital
    curve = [initial_capital]
    peak = initial_capital
    max_dd = 0.0
    for p in pnls:
        equity += p
        curve.append(equity)
        if equity > peak:
            peak = equity
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)
    out["max_drawdown_pct"] = round(max_dd, 3)
    rets = pd.Series(curve, dtype=float).pct_change().dropna()
    if len(rets) < 2 or rets.std() == 0:
        return out
    trades_per_year = len(pnls) * 365.0 / max(span_days, 1.0)
    ann = math.sqrt(max(trades_per_year, 1e-9))
    sr_pt = float(rets.mean() / rets.std())
    downside = rets[rets < 0]
    sortino_pt = (
        float(rets.mean() / downside.std())
        if len(downside) > 1 and downside.std() > 0 else 0.0
    )
    out["sharpe_per_trade"] = round(sr_pt, 4)
    out["sharpe_ann_factor"] = round(ann, 4)
    out["sharpe_ratio"] = round(sr_pt * ann, 3)
    out["sortino_ratio"] = round(sortino_pt * ann, 3)
    return out


def run_backtest(
    compiled: CompiledStrategy,
    *,
    start_date: str,
    end_date: str,
    initial_capital: float = 10_000.0,
    fee_rate_maker: float = BASE_MAKER_FEE,
    fee_rate_taker: float = BASE_TAKER_FEE,
    include_funding: bool = True,
    slippage_bps: float | None = None,  # None = compute from timeframe
    llm_review_api_key: str | None = None,
    cost_model: Callable | None = None,
) -> BacktestResult:
    # Cross-sectional baskets (World 4 / T3) have no price-feed — they route to the
    # dedicated vectorized portfolio engine. Check this FIRST, before the
    # price-feed guard below.
    if getattr(compiled, "cross_sectional", None):
        from harness_core.engine.cross_sectional import run_cross_sectional_backtest
        return run_cross_sectional_backtest(
            compiled, start_date=start_date, end_date=end_date, initial_capital=initial_capital,
        )

    if getattr(compiled, "carry", None):
        from harness_core.engine.carry import run_carry_backtest
        return run_carry_backtest(
            compiled, start_date=start_date, end_date=end_date, initial_capital=initial_capital,
        )

    if getattr(compiled, "pairs", None):
        from harness_core.engine.relative_value import run_pairs_backtest
        return run_pairs_backtest(
            compiled, start_date=start_date, end_date=end_date, initial_capital=initial_capital,
        )

    # Formula representation (PRD Req 7): an alpha expression + config envelope
    # (NOT a node graph). Validate then evaluate via the in-house vectorized
    # formula engine. Routed FIRST, before the price-feed guard, like the other
    # vectorized engines above.
    if getattr(compiled, "formula", None):
        from harness_core.compiler.formula_validator import validate_formula_dsl
        from harness_core.engine.formula import evaluate_formula

        expr = compiled.formula.get("expression", "")
        cfg = compiled.formula.get("config", {}) or {}
        check = validate_formula_dsl(expr, cfg)
        if not check["ok"]:
            return BacktestResult(
                status="error",
                error="formula validation failed: " + "; ".join(check["errors"]),
                error_code="FORMULA_INVALID",
            )
        return evaluate_formula(
            expr, cfg, start_date=start_date, end_date=end_date, initial_capital=initial_capital,
        )

    if not compiled.price_feeds:
        return BacktestResult(status="error", error="No price-feed node found", error_code="NO_DATA_SOURCE")

    # Stock graphs go through the dedicated adapter that reads cached
    # Alpaca bars and builds an Equity instrument with cash account
    # semantics.  The split is deliberate — stock validation needs to
    # gate on cache coverage BEFORE booting Nautilus, and the crypto
    # path's synthetic-fallback chain would actively undermine the
    # "never silently substitute data" promise for stocks.
    if compiled.asset_class == "stock":
        from harness_core.engine.stocks import run_stock_backtest
        return run_stock_backtest(
            compiled,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            slippage_bps=slippage_bps,
            llm_review_api_key=llm_review_api_key,
        )

    # Master clock = the highest-frequency feed (shortest timeframe).
    # On ties (two feeds at the same TF), sort by feed id for determinism.
    # Ordering price_feeds ascending so price_feeds[0] is the master is
    # the convention the strategy and the rest of this file rely on for
    # multi-feed master-clock alignment (Wave 1 Step 4 follow-up).
    def _tf_minutes(pf: dict[str, Any]) -> tuple[int, str]:
        tf = (pf.get("params") or {}).get("timeframe", "1h")
        return (TIMEFRAME_MINUTES.get(tf, 60), pf.get("id", ""))

    compiled.price_feeds.sort(key=_tf_minutes)
    feed = compiled.price_feeds[0]
    asset = feed["params"].get("asset", "BTC/USDT:USDT")
    timeframe = feed["params"].get("timeframe", "1h")
    exchange = feed["params"].get("exchange", "bybit")

    # Resolve slippage_bps with priority:
    #   1. explicit run_backtest(slippage_bps=...) kwarg (caller override)
    #   2. the market-order execution node's `slippage_bps` param (what the
    #      user set on the canvas)
    #   3. _bar_size_aware_slippage_bps(timeframe) (sensible default)
    #
    # Pre-fix, only paths 1 and 3 were checked — the canvas value was
    # silently ignored. Setting slippage_bps=70 on the market-order node
    # produced identical fills to slippage_bps=0; the engine fell back to
    # the bar-size default in both cases. This violated the platform's
    # core promise that node params control engine behavior.
    if slippage_bps is None:
        for _ex in compiled.execution:
            if _ex.get("type") in {"market-order", "limit-order"}:
                _node_slip = (_ex.get("params") or {}).get("slippage_bps")
                if _node_slip is not None:
                    try:
                        slippage_bps = float(_node_slip)
                    except (TypeError, ValueError):
                        pass
                break
    effective_slippage_bps = slippage_bps if slippage_bps is not None else _bar_size_aware_slippage_bps(timeframe)

    start_dt = parse_iso(start_date)
    end_dt = parse_iso(end_date)
    if end_dt <= start_dt:
        return BacktestResult(status="error", error="end_date must be after start_date", error_code="INVALID_PARAMETER")

    # Load every declared price-feed independently — keyed by feed_id
    # (the node id), not by asset. Phase 1 of Pine importer: this
    # surfaces multi-TF strategies' bar counts via result.feed_bar_counts.
    # The master feed (highest frequency, sorted above) drives the
    # Nautilus bar-walk clock; lower-frequency feeds are then aligned
    # to the master clock below by forward-filling their last-closed
    # bar so downstream indicators wired to a lower-TF feed see the
    # correct most-recently-closed value at every master bar.
    feed_frames: dict[str, "pd.DataFrame"] = {}
    feed_bar_counts: dict[str, int] = {}
    data_source = "unknown"
    for pf in compiled.price_feeds:
        feed_id = pf["id"]
        pf_asset = pf["params"].get("asset", "BTC/USDT:USDT")
        pf_tf = pf["params"].get("timeframe", "1h")
        pf_exchange = pf["params"].get("exchange", "bybit")
        pf_df, pf_source = load_ohlcv(pf_asset, pf_tf, start_dt, end_dt, exchange=pf_exchange)
        feed_frames[feed_id] = pf_df
        feed_bar_counts[feed_id] = len(pf_df)
        if feed_id == feed["id"]:
            data_source = pf_source

    df = feed_frames[feed["id"]]

    # Master-clock alignment: for each non-master feed, reindex onto
    # the master's timestamp index using forward-fill, so at any master
    # bar the aligned value reflects the lower-TF feed's most recently
    # closed bar. We also build a per-feed "closed-bar index map" so
    # the strategy can track when the lower-TF feed actually advanced
    # to a new closed bar (needed by indicators sourced from that feed).
    aligned_feed_frames: dict[str, "pd.DataFrame"] = {}
    feed_advance_idx: dict[str, list[int]] = {}
    if not df.empty:
        master_idx = df.index
        for pf in compiled.price_feeds:
            pf_id = pf["id"]
            pf_df = feed_frames[pf_id]
            if pf_id == feed["id"]:
                aligned_feed_frames[pf_id] = pf_df
                # Master advances every bar.
                feed_advance_idx[pf_id] = list(range(len(pf_df)))
                continue
            if pf_df.empty:
                # Coarser TF with no rows in the window — publish zeros
                # (consumers should never hit this in practice).
                aligned_feed_frames[pf_id] = pd.DataFrame(
                    0.0,
                    index=master_idx,
                    columns=["open", "high", "low", "close", "volume"],
                )
                feed_advance_idx[pf_id] = [-1] * len(master_idx)
                continue
            # Reindex onto master clock with forward-fill of last-closed
            # bar. `merge_asof(direction="backward")` picks the lower-TF
            # bar whose timestamp is <= the master timestamp. The first
            # master bars before the first lower-TF bar fall back to
            # the first lower-TF bar's values (clamped) so warmup
            # produces consistent state.
            master_ts = pd.Series(master_idx, index=master_idx, name="master_ts")
            lower = pf_df.copy()
            lower["__lower_idx"] = range(len(lower))
            merged = pd.merge_asof(
                master_ts.reset_index(drop=True).to_frame(name="ts"),
                lower.reset_index().rename(columns={"timestamp": "ts"}),
                on="ts",
                direction="backward",
            )
            # Rows before the first lower-TF bar will have NaN. Fill
            # with the first lower-TF bar's values (any consumer that
            # treats those bars as "warmup" will discard them, but we
            # must not publish NaN into `_vars`).
            first_lower = pf_df.iloc[0]
            for col in ("open", "high", "low", "close", "volume"):
                merged[col] = merged[col].fillna(float(first_lower[col]))
            merged["__lower_idx"] = merged["__lower_idx"].fillna(-1).astype(int)
            merged.index = master_idx
            aligned_feed_frames[pf_id] = merged[["open", "high", "low", "close", "volume"]]
            feed_advance_idx[pf_id] = merged["__lower_idx"].tolist()

    reference_price = None
    try:
        reference_price = float(df["close"].dropna().median()) if not df.empty else None
    except Exception:  # noqa: BLE001 - precision fallback is safe
        reference_price = None
    # Fold the platform builder fee into maker/taker once per run, and thread
    # the (previously inert) per-request fee rates through to the instrument so
    # the modelled exchange fee == the fee a live deployment actually pays.
    from harness_core.engine.fees import builder_fee_fraction

    _bf = builder_fee_fraction()
    instrument = make_perpetual_instrument(
        asset,
        exchange,
        reference_price=reference_price,
        maker_fee=fee_rate_maker + _bf,
        taker_fee=fee_rate_taker + _bf,
    )
    instrument_id = instrument.id
    venue = instrument_id.venue

    step, unit = bar_spec_from_timeframe(timeframe)
    bar_type_str = f"{instrument_id}-{step}-{unit}-LAST-EXTERNAL"
    bar_type = BarType.from_str(bar_type_str)

    engine_config = BacktestEngineConfig(
        trader_id="KVANTS-BT-001",
        logging=LoggingConfig(bypass_logging=True),
    )
    engine = BacktestEngine(config=engine_config)
    quote_ccy = USDC if exchange.lower() in {"hyperliquid", "lighter"} else USDT
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=quote_ccy,
        starting_balances=[Money(initial_capital, quote_ccy)],
        fill_model=FillModel(
            prob_fill_on_limit=0.95,
            prob_slippage=0.5,
        ),
        latency_model=LatencyModel(base_latency_nanos=50_000_000),
    )
    engine.add_instrument(instrument)

    bars = _df_to_nautilus_bars(df, bar_type, instrument.price_precision, instrument.size_precision)
    engine.add_data(bars)

    strategy_config = CompiledKvantsStrategyConfig(
        compiled_json=ir_to_json(compiled),
        instrument_id=str(instrument_id),
        bar_type=str(bar_type),
    )
    strategy = CompiledKvantsStrategy(config=strategy_config)
    # Inject LLM-review state on the strategy AFTER instantiation so
    # the BYOK key doesn't have to pass through Nautilus's frozen
    # config struct. Both attributes are no-ops when the graph doesn't
    # have an llm-decision-review node — the strategy's _llm_decision_review
    # method short-circuits when no node is present.
    strategy._llm_review_api_key = llm_review_api_key
    strategy._llm_review_run_mode = "backtest"
    # Inject the aligned per-feed OHLCV frames + per-feed closed-bar
    # advance index. Same post-init injection pattern: the data is too
    # large to pickle through Nautilus's frozen msgspec config struct,
    # and it's purely engine-side state that the live runner reconstructs
    # from venue streams instead. The strategy reads these on each
    # `on_bar` to publish per-feed OHLCV scalars and advance per-feed
    # bar histories for non-master indicators.
    strategy._aligned_feed_frames = aligned_feed_frames
    strategy._feed_advance_idx = feed_advance_idx
    strategy._master_feed_id = feed["id"]

    # Funding-rate feeds (World-2 carry): load the real funding history per node and
    # forward-fill it onto the master bar clock, so each bar exposes the most-recent
    # funding rate as a readable scalar. Injected post-init like the OHLCV frames.
    funding_frames: dict[str, "pd.Series"] = {}
    for fn in getattr(compiled, "funding_feeds", []):
        try:
            from harness_core.data_service.ccxt_funding import get_funding_series
            fp = fn.get("params", {}) or {}
            f_asset = fp.get("asset", asset)
            f_exch = fp.get("exchange", "binance")
            fs = get_funding_series(f_asset, f_exch, start_dt, end_dt)
            if fs is None or fs.empty:
                logging.getLogger(__name__).warning(f"funding feed {fn['id']}: no data ({f_asset}@{f_exch})")
                continue
            aligned = fs.reindex(df.index.union(fs.index)).sort_index().ffill().reindex(df.index)
            funding_frames[fn["id"]] = aligned
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning(f"funding feed {fn['id']} load failed: {e}")
    strategy._funding_frames = funding_frames
    engine.add_strategy(strategy)

    try:
        engine.run()
    except Exception as exc:
        engine.dispose()
        return BacktestResult(status="error", error=f"Engine failed: {exc}", error_code="ENGINE_ERROR")

    metrics, equity_curve, trades = _extract_results(engine, venue, initial_capital, df)

    # _extract_results returns direction="flat" for closed Nautilus positions;
    # _enrich_trades_with_log walks our position_log to recover the real long/short.
    # Realism overlays MUST run after the direction is reconciled or they skip all trades.
    position_log = list(strategy.position_log)
    mark_history = list(strategy._mark_history)
    trades = _enrich_trades_with_log(trades, position_log, mark_history)

    # Realism overlay 1: shift fills from bar-close to next-bar-open.
    # Stacked first because all subsequent stages assume the realistic price.
    trades = _apply_next_bar_open_fill(trades, df, latency_bars=1)

    # Realism overlay 2: bar-size-aware slippage on top of the next-bar-open price.
    trades = _apply_slippage_to_trades(trades, effective_slippage_bps)

    # Realism overlay 3: pro-rata funding for each bar held.
    funding_interval_h = _venue_funding_interval_hours(exchange)
    if include_funding:
        trades = _apply_funding_to_trades(
            trades, df,
            timeframe=timeframe,
            funding_interval_hours=funding_interval_h,
            avg_funding_rate_per_interval=0.0001,
        )

    # Realism overlay 4: liquidation detection (worst-case bar low/high vs initial margin).
    trades, liq_summary = _detect_liquidations(trades, df, initial_capital=initial_capital)

    metrics = _recompute_pnl_metrics(metrics, trades, initial_capital)

    # Realism overlay 5: intra-bar drawdown for the equity curve so DD reflects
    # what a real trader saw, not just bar-close marks.
    equity_curve, max_dd_intrabar = _add_intrabar_drawdown(equity_curve, trades, df, initial_capital)
    metrics["max_drawdown_pct_intrabar"] = max_dd_intrabar

    # CRITICAL-5 + CRITICAL-6: recompute risk-adjusted metrics from the
    # POST-overlay trades with a frequency-correct annualization, so the
    # live-deploy validation gate doesn't read pre-cost Sharpe/Sortino/DD
    # computed on a per-fill curve × √252. Drawdown is the worse of the
    # trade-based and intra-bar figures so crisis_stress isn't optimistic.
    _risk = _risk_metrics_from_trades(trades, initial_capital, (end_dt - start_dt).days)
    metrics["sharpe_ratio"] = _risk["sharpe_ratio"]
    metrics["sortino_ratio"] = _risk["sortino_ratio"]
    metrics["max_drawdown_pct"] = round(max(_risk["max_drawdown_pct"], max_dd_intrabar or 0.0), 3)
    metrics["sharpe_per_trade"] = _risk["sharpe_per_trade"]
    metrics["sharpe_ann_factor"] = _risk["sharpe_ann_factor"]

    monthly = _monthly_returns(equity_curve)
    validation = _validation_gate(trades, metrics)

    engine.dispose()

    metrics["data_source"] = data_source
    metrics["timeframe"] = timeframe
    metrics["effective_slippage_bps"] = effective_slippage_bps
    metrics["effective_slippage_source"] = "explicit" if slippage_bps is not None else "bar_size_aware"
    metrics["fill_model"] = "next_bar_open+1"

    # ─── Entry diagnostic ───────────────────────────────────────────
    # Answers the recurring "why 0 trades?" question. When trade_count
    # is 0 the user otherwise can't tell:
    #   - did the entry condition never evaluate True (LLM authored a
    #     too-restrictive strategy) — `signal_fired` will be 0
    #   - or did it fire often but every entry was blocked by sizing /
    #     instrument / qty quantization
    # Each blocked-* counter pins one specific skip path in
    # CompiledKvantsStrategy._check_entries.
    try:
        bars_total = int(getattr(strategy, "_diag_bars_total", 0))
        bars_seen = int(strategy._diag_bars_seen)
        bars_warmup_only = int(getattr(strategy, "_diag_bars_warmup_only", 0))
        bars_in_position = int(getattr(strategy, "_diag_bars_in_position", 0))
        metrics["entry_diagnostic"] = {
            # bars_total       = every on_bar invocation
            # bars_seen        = bars where _check_entries ran (post-
            #                    warmup, portfolio flat)
            # bars_warmup_only = bars skipped because indicators
            #                    weren't ready yet (legitimate)
            # bars_in_position = bars skipped because we already had
            #                    a position open (very different signal
            #                    than "indicators not ready")
            # warmup_bars      = back-compat alias for bars_warmup_only.
            #                    Pre-fix this was `bars_total - bars_seen`
            #                    which conflated warmup with in-position
            #                    bars, leading to wrong diagnoses like
            #                    "5,965 warmup bars on a 21-bar window."
            "bars_total": bars_total,
            "bars_seen": bars_seen,
            "bars_warmup_only": bars_warmup_only,
            "bars_in_position": bars_in_position,
            "warmup_bars": bars_warmup_only,
            "signal_fired_per_node": dict(strategy._diag_signal_fired),
            "signal_fired_total": int(sum(strategy._diag_signal_fired.values())),
            "entry_attempts": int(strategy._diag_entry_attempts),
            "blocked_already_in_position": int(strategy._diag_blocked_already_in_position),
            "blocked_qty_zero": int(strategy._diag_blocked_qty_zero),
            "blocked_qty_zero_reasons": dict(
                getattr(strategy, "_diag_blocked_qty_zero_reasons", {})
            ),
            "blocked_instrument_missing": int(strategy._diag_blocked_instrument_missing),
            "blocked_quantity_decimal_zero": int(strategy._diag_blocked_quantity_decimal_zero),
            "entries_submitted": int(strategy._diag_entries_submitted),
            # Without these two, rejected orders silently disappear into the
            # "submitted minus filled" gap with no explanation.
            "rejected_orders": int(getattr(strategy, "_diag_rejected_orders", 0)),
            "denied_orders": int(getattr(strategy, "_diag_denied_orders", 0)),
            # Risk-rule counters — these track the engine honouring the
            # max-drawdown-limit / max-exposure nodes the LLM emitted.
            # Pre-fix, these were silently ignored; now they fire and
            # the counts let the user verify the rules engaged.
            # (finding 4 in the LLM-to-IR audit)
            "blocked_max_dd": int(getattr(strategy, "_diag_blocked_max_dd", 0)),
            "blocked_max_exposure": int(getattr(strategy, "_diag_blocked_max_exposure", 0)),
        }
        # LLM decision-review counters — surfaced only when the node
        # was present in the graph. Lets the user see how the LLM
        # sanity-check actually engaged across the run.
        metrics["llm_review_diagnostic"] = {
            "called": int(getattr(strategy, "_diag_llm_review_called", 0)),
            "approved": int(getattr(strategy, "_diag_llm_review_approved", 0)),
            "blocked": int(getattr(strategy, "_diag_llm_review_blocked", 0)),
            "modified": int(getattr(strategy, "_diag_llm_review_modified", 0)),
            "errored": int(getattr(strategy, "_diag_llm_review_errored", 0)),
            "budget_hit": int(getattr(strategy, "_diag_llm_review_budget_hit", 0)),
        }
        # Exit-side mirror: counts each exit pathway. trade_count and
        # exit_total should roughly match — if they don't, the gap
        # signals lost exits (Nautilus close_position failed) or
        # double-counting somewhere.
        exit_sl = int(getattr(strategy, "_diag_exit_stop_loss", 0))
        exit_tp = int(getattr(strategy, "_diag_exit_take_profit", 0))
        exit_sig = int(getattr(strategy, "_diag_exit_signal", 0))
        exit_te = int(getattr(strategy, "_diag_exit_time_exit", 0))
        exit_flip = int(getattr(strategy, "_diag_exit_flip", 0))
        exit_dd = int(getattr(strategy, "_diag_exit_max_dd", 0))
        exit_other = int(getattr(strategy, "_diag_exit_other", 0))
        # Forensic counters: how often did the time-exit fire when
        # SL/TP would have crossed on the same bar? Non-zero values
        # mean the priority-fix at de3dd15 isn't taking effect on
        # this run — either the binary is stale or there's a state
        # bug bypassing the SL/TP check. Pre-fix counters didn't
        # exist because the check ran after time-exit and "would
        # have" was the normal case.
        time_exit_but_sl = int(getattr(strategy, "_diag_time_exit_but_sl_would_have_fired", 0))
        time_exit_but_tp = int(getattr(strategy, "_diag_time_exit_but_tp_would_have_fired", 0))
        exit_rejected = int(getattr(strategy, "_diag_exit_rejected_orders", 0))
        exit_denied = int(getattr(strategy, "_diag_exit_denied_orders", 0))
        metrics["exit_diagnostic"] = {
            "stop_loss": exit_sl,
            "take_profit": exit_tp,
            "signal": exit_sig,
            "flip_signal": exit_flip,
            "time_exit": exit_te,
            "max_dd": exit_dd,
            "other": exit_other,
            "total": exit_sl + exit_tp + exit_sig + exit_flip + exit_te + exit_dd + exit_other,
            "time_exit_but_sl_would_have_fired": time_exit_but_sl,
            "time_exit_but_tp_would_have_fired": time_exit_but_tp,
            "rejected_orders": exit_rejected,
            "denied_orders": exit_denied,
            # Pending-fill state-preservation counter — non-zero
            # confirms the HFT V9 bug-window was hit on this run and
            # the fix engaged (preserving SL/TP across the submit→
            # fill timing window).
            "pending_fill_state_preserved": int(
                getattr(strategy, "_diag_pending_fill_state_preserved", 0)
            ),
            # Close-side symmetric guard — counts how often the
            # double-close attempt was blocked (the bug where exit
            # signals re-fire while the prior close is still in
            # flight). Pre-guard, these would have been phantom
            # exits inflating _diag_exit_signal / time_exit.
            "close_in_flight_blocked": int(
                getattr(strategy, "_diag_close_in_flight_blocked", 0)
            ),
            "close_in_flight_timeout": int(
                getattr(strategy, "_diag_close_in_flight_timeout", 0)
            ),
        }
        # New system_health-facing counters (referenced by
        # app/engine/system_health.py to flag silent-fallback bugs).
        metrics["silent_fallback_diagnostic"] = {
            "formula_eval_errors": int(
                getattr(strategy, "_diag_formula_eval_errors", 0)
            ),
            "manual_indicator_skips": dict(
                getattr(strategy, "_diag_manual_indicator_skips", {})
            ),
            "manual_indicator_skips_total": int(
                sum(
                    (getattr(strategy, "_diag_manual_indicator_skips", {}) or {}).values()
                )
            ),
        }
        # Multi-feed master-clock alignment diagnostic. Non-zero
        # `bars_aligned` confirms the alignment pass ran on this
        # backtest. `feed_advance_counts` is per-feed-id — for a
        # 5m+1h strategy the 5m count should match the master bar
        # count and the 1h count should be ~1/12th. A 1h count
        # equal to the 5m count would mean the alignment carry-
        # forward did not engage and the 1h indicator advanced on
        # every 5m bar (the bug this work is meant to fix).
        metrics["multi_feed_alignment"] = {
            "bars_aligned": int(getattr(strategy, "_diag_multi_feed_bars_aligned", 0)),
            "feed_advance_counts": dict(
                getattr(strategy, "_diag_feed_advance_counts", {})
            ),
            "master_feed_id": getattr(strategy, "_master_feed_id", None),
        }
    except AttributeError:
        # Older strategy instances without the diag fields — be defensive
        # rather than crash the whole backtest just because diagnostics
        # didn't initialize for some reason.
        metrics["entry_diagnostic"] = None
        metrics["exit_diagnostic"] = None
    metrics["funding_interval_hours"] = funding_interval_h
    metrics["total_funding_cost_usd"] = round(sum(float(t.get("funding_cost_usd") or 0) for t in trades), 2)
    metrics["liquidation_count"] = liq_summary["liquidation_count"]
    metrics["max_margin_used_pct"] = liq_summary["max_margin_used_pct"]
    metrics["would_have_liquidated"] = liq_summary["would_have_liquidated"]
    benchmark = _benchmark_buy_and_hold(df, initial_capital)
    metrics["benchmark_return_pct"] = benchmark["return_pct"]
    metrics["benchmark_max_drawdown_pct"] = benchmark["max_drawdown_pct"]
    metrics["alpha_pct"] = round(metrics["total_return_pct"] - benchmark["return_pct"], 3)

    trades = _stamp_concurrent_context(
        trades,
        df=df,
        asset=asset,
        exchange=exchange,
        timeframe=timeframe,
        position_log=position_log,
    )

    # Pine-custom dispatch stats (Task 14.2). dict copy so the result is
    # independent of the strategy instance once Nautilus dispose() runs.
    # Also mirrored into metrics so callers reading the dict-style payload
    # (e.g. `result.to_dict()["metrics"]["custom_node_stats"]`) see it
    # without having to learn the top-level field.
    custom_node_stats = dict(getattr(strategy, "_custom_node_stats", {}) or {})
    if custom_node_stats:
        metrics["custom_node_stats"] = custom_node_stats

    return BacktestResult(
        status="ok",
        metrics=metrics,
        equity_curve=equity_curve,
        trades=trades,
        monthly_returns=monthly,
        validation_gate=validation,
        position_log=position_log,
        mark_history=mark_history,
        benchmark_curve=benchmark["curve"],
        feed_bar_counts=feed_bar_counts,
        custom_node_stats=custom_node_stats,
    )


def _stamp_concurrent_context(
    trades: list[dict[str, Any]],
    *,
    df: pd.DataFrame,
    asset: str,
    exchange: str,
    timeframe: str,
    position_log: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Add regime/vol/ATR/factor exposures at entry to each trade row.

    These are captured AT THE ENTRY BAR using only data available up to that bar
    so the brain components can compute meaningful per-trade attributions later.
    """
    if not trades or df is None or df.empty:
        return trades

    df_indexed = df.copy()
    if not isinstance(df_indexed.index, pd.DatetimeIndex):
        return trades

    closes = df_indexed["close"].astype(float)
    log_ret = np.log(closes / closes.shift(1)).fillna(0)

    btc_proxy = log_ret.rolling(20, min_periods=5).mean().fillna(0)
    momentum_factor = (closes / closes.shift(20) - 1).fillna(0)
    meanrev_factor = (closes / closes.rolling(20, min_periods=5).mean() - 1).fillna(0)

    enriched: list[dict[str, Any]] = []
    for t in trades:
        entry_iso = t.get("entry_time", "")
        if not entry_iso:
            enriched.append(t)
            continue
        try:
            entry_ts = pd.Timestamp(entry_iso)
            if entry_ts.tzinfo is None:
                entry_ts = entry_ts.tz_localize("UTC")
        except Exception:
            enriched.append(t)
            continue

        idx_pos = df_indexed.index.searchsorted(entry_ts)
        if idx_pos >= len(df_indexed):
            idx_pos = len(df_indexed) - 1
        if idx_pos < 0:
            idx_pos = 0

        window_end = idx_pos + 1
        window_start = max(0, window_end - 60)
        window = df_indexed.iloc[window_start:window_end]
        regime_reading = detect_regime(window) if len(window) >= 20 else None

        btc_beta = float(btc_proxy.iloc[idx_pos]) if idx_pos < len(btc_proxy) else 0.0
        momentum = float(momentum_factor.iloc[idx_pos]) if idx_pos < len(momentum_factor) else 0.0
        meanrev = float(meanrev_factor.iloc[idx_pos]) if idx_pos < len(meanrev_factor) else 0.0

        atr_window = window.tail(14)
        if len(atr_window) >= 5:
            high = atr_window["high"].astype(float)
            low = atr_window["low"].astype(float)
            close = atr_window["close"].astype(float)
            prev_close = close.shift(1)
            tr = pd.concat([(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
            atr = float(tr.mean())
        else:
            atr = 0.0

        enriched.append({
            **t,
            "asset": asset,
            "exchange": exchange,
            "timeframe": timeframe,
            "regime_at_entry": regime_reading.regime if regime_reading else "unknown",
            "vol_at_entry": regime_reading.vol_annualised if regime_reading else 0.0,
            "atr_at_entry": atr,
            "trend_strength_at_entry": regime_reading.trend_strength if regime_reading else 0.0,
            "factor_btc_beta": btc_beta,
            "factor_momentum_beta": momentum,
            "factor_meanrev_beta": meanrev,
            "factor_residual_alpha": 0.0,
            "btc_corr_window": float(log_ret.iloc[max(0, idx_pos - 30):idx_pos].abs().mean()) if idx_pos >= 5 else 0.0,
        })
    return enriched


def _extract_results(
    engine: BacktestEngine,
    venue: Venue,
    initial_capital: float,
    df: pd.DataFrame,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    account_report = engine.trader.generate_account_report(venue)
    fills_report = engine.trader.generate_order_fills_report()
    positions_report = engine.trader.generate_positions_report()

    final_equity = initial_capital
    if account_report is not None and not account_report.empty:
        last_total = account_report.iloc[-1].get("total")
        if last_total is not None:
            try:
                final_equity = float(str(last_total).split()[0])
            except (ValueError, IndexError):
                pass

    equity_curve: list[dict[str, Any]] = []
    if account_report is not None and not account_report.empty:
        for ts, row in account_report.iterrows():
            total = row.get("total")
            if total is None:
                continue
            try:
                equity = float(str(total).split()[0])
            except (ValueError, IndexError):
                continue
            equity_curve.append(
                {
                    "timestamp": pd.Timestamp(ts).isoformat(),
                    "equity": round(equity, 4),
                }
            )

    if not equity_curve:
        equity_curve = [
            {"timestamp": df.index[0].isoformat(), "equity": initial_capital},
            {"timestamp": df.index[-1].isoformat(), "equity": final_equity},
        ]

    peak = initial_capital
    for pt in equity_curve:
        peak = max(peak, pt["equity"])
        pt["drawdown_pct"] = (peak - pt["equity"]) / peak * 100 if peak > 0 else 0

    trades: list[dict[str, Any]] = []
    if positions_report is not None and not positions_report.empty:
        for _, row in positions_report.iterrows():
            realized_pnl = row.get("realized_pnl")
            try:
                pnl = float(str(realized_pnl).split()[0]) if realized_pnl is not None and not pd.isna(realized_pnl) else 0.0
            except (ValueError, IndexError):
                pnl = 0.0

            entry_price = _try_float(row.get("avg_px_open"))
            exit_price = _try_float(row.get("avg_px_close"))
            qty = _try_float(row.get("quantity"))
            side_raw = str(row.get("side", "FLAT"))
            direction = "long" if "LONG" in side_raw else ("short" if "SHORT" in side_raw else "flat")

            ts_opened = row.get("ts_opened")
            ts_closed = row.get("ts_closed")
            entry_iso = pd.Timestamp(ts_opened).isoformat() if ts_opened is not None and not pd.isna(ts_opened) else ""
            exit_iso = pd.Timestamp(ts_closed).isoformat() if ts_closed is not None and not pd.isna(ts_closed) else ""

            trades.append(
                {
                    "entry_time": entry_iso,
                    "exit_time": exit_iso,
                    "direction": direction,
                    "entry_price": entry_price,
                    "exit_price": exit_price,
                    "quantity": qty,
                    "pnl": round(pnl, 4),
                    "pnl_pct": round(
                        (pnl / max(entry_price * qty, 1e-9)) * 100 if entry_price and qty else 0.0, 3
                    ),
                    "exit_reason": "closed",
                }
            )

    metrics = _compute_metrics(initial_capital, final_equity, equity_curve, trades)
    return metrics, equity_curve, trades


def _benchmark_buy_and_hold(df: pd.DataFrame, initial_capital: float) -> dict[str, Any]:
    """Buy-and-hold benchmark — buy at first close, hold to last close, no fees."""
    if df.empty:
        return {"return_pct": 0.0, "max_drawdown_pct": 0.0, "curve": []}
    first = float(df["close"].iloc[0])
    if first <= 0:
        return {"return_pct": 0.0, "max_drawdown_pct": 0.0, "curve": []}
    units = initial_capital / first
    closes = df["close"].astype(float)
    equity = closes * units
    peak = equity.cummax()
    dd = (peak - equity) / peak * 100
    curve = [
        {"timestamp": ts.isoformat(), "equity": round(float(e), 4), "drawdown_pct": round(float(d), 4)}
        for ts, e, d in zip(df.index, equity, dd)
    ]
    return {
        "return_pct": round(float(equity.iloc[-1] / initial_capital - 1) * 100, 3),
        "max_drawdown_pct": round(float(dd.max()), 3),
        "curve": curve,
    }


def _enrich_trades_with_log(
    trades: list[dict[str, Any]],
    position_log: list[dict[str, Any]],
    mark_history: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Walk position_log to derive per-trade event timeline + MFE/MAE.

    Trades from positions_report are correlated to position_id by entry timestamp,
    since Nautilus's report doesn't carry our internal ID.
    """
    events_by_pos: dict[int, list[dict[str, Any]]] = {}
    for ev in position_log:
        pid = ev.get("position_id")
        if pid is None:
            continue
        events_by_pos.setdefault(int(pid), []).append(ev)

    marks_by_pos: dict[int, list[dict[str, Any]]] = {}
    for m in mark_history:
        pid = int(m["position_id"])
        marks_by_pos.setdefault(pid, []).append(m)

    entries_by_pos: dict[int, dict[str, Any]] = {}
    for pid, events in events_by_pos.items():
        for ev in events:
            if ev["event"] == "entry_signal":
                entries_by_pos[pid] = ev
                break

    pos_ids_by_entry_minute: dict[str, int] = {
        ev["timestamp"][:16]: pid for pid, ev in entries_by_pos.items()
    }

    enriched: list[dict[str, Any]] = []
    used_pids: set[int] = set()
    for t in trades:
        entry_ts = t.get("entry_time", "")
        pid = pos_ids_by_entry_minute.get(entry_ts[:16]) if entry_ts else None
        if pid is None or pid in used_pids:
            for p in sorted(entries_by_pos):
                if p not in used_pids:
                    pid = p
                    break

        if pid is not None:
            used_pids.add(pid)

        events = events_by_pos.get(pid, []) if pid is not None else []
        marks = marks_by_pos.get(pid, []) if pid is not None else []

        mfe_pct = max((m.get("unrealized_pnl", 0) for m in marks), default=0.0)
        mae_pct = min((m.get("unrealized_pnl", 0) for m in marks), default=0.0)
        bars_held = len(marks)

        direction = t.get("direction") or ""
        if direction in {"flat", ""} and pid is not None:
            entry = entries_by_pos.get(pid)
            if entry and entry.get("detail", "").startswith("LONG"):
                direction = "long"
            elif entry and entry.get("detail", "").startswith("SHORT"):
                direction = "short"

        qty = t.get("quantity") or 0.0
        if (qty == 0.0 or qty is None) and pid is not None:
            entry = entries_by_pos.get(pid)
            if entry and entry.get("quantity"):
                qty = float(entry["quantity"])

        # Pull leverage from the entry log so utilization metrics reflect what
        # the strategy actually applied (positions_report doesn't carry it).
        leverage = t.get("leverage")
        if (leverage is None or leverage == 0) and pid is not None:
            entry = entries_by_pos.get(pid)
            if entry and entry.get("leverage"):
                leverage = float(entry["leverage"])

        # Derive the REAL exit_reason from position_log events. Nautilus's
        # positions_report doesn't carry our reason (just "closed"); the
        # strategy logged exit_stop_loss / exit_take_profit / exit_signal /
        # exit_time_exit events when it closed. Without this enrichment,
        # the downstream `_apply_next_bar_open_fill` can't tell SL/TP exits
        # from signal exits → it shifts every exit to next-bar-open
        # (finding 3 in the audit). Pull the most specific exit event.
        exit_reason = t.get("exit_reason") or "closed"
        for ev in events:
            et = (ev.get("event") or "")
            if et.startswith("exit_") and len(et) > 5:
                exit_reason = et[5:]  # "exit_stop_loss" → "stop_loss"
                break

        t = {
            **t,
            "direction": direction,
            "quantity": qty,
            "leverage": leverage if leverage is not None else 1.0,
            "position_id": pid,
            "events": events,
            "mark_history": marks,
            "bars_held": bars_held,
            "max_favorable_pnl": round(mfe_pct, 4),
            "max_adverse_pnl": round(mae_pct, 4),
            "exit_reason": exit_reason,
        }
        enriched.append(t)
    return enriched


def _try_float(val: Any) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _compute_metrics(
    initial_capital: float,
    final_equity: float,
    equity_curve: list[dict[str, Any]],
    trades: list[dict[str, Any]],
) -> dict[str, Any]:
    if not equity_curve:
        return {"total_return_pct": 0, "trade_count": 0}

    eq = pd.Series([p["equity"] for p in equity_curve], dtype=float)
    returns = eq.pct_change().dropna()
    total_return_pct = (final_equity / initial_capital - 1) * 100
    max_dd = max((p["drawdown_pct"] for p in equity_curve), default=0)

    if len(returns) > 1 and returns.std() > 0:
        sharpe = float(returns.mean() / returns.std() * np.sqrt(252))
        downside = returns[returns < 0]
        sortino = (
            float(returns.mean() / downside.std() * np.sqrt(252))
            if len(downside) > 1 and downside.std() > 0
            else 0.0
        )
    else:
        sharpe = 0.0
        sortino = 0.0

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_rate = len(wins) / len(trades) if trades else 0
    avg_win = float(np.mean([t["pnl"] for t in wins])) if wins else 0
    avg_loss = float(np.mean([abs(t["pnl"]) for t in losses])) if losses else 0
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    profit_factor: float | None = None
    if gross_loss > 0:
        profit_factor = round(float(gross_win / gross_loss), 3)
    elif gross_win > 0:
        profit_factor = None

    return {
        "total_return_pct": round(total_return_pct, 3),
        "final_equity": round(final_equity, 2),
        "sharpe_ratio": round(sharpe, 3),
        "sortino_ratio": round(sortino, 3),
        "max_drawdown_pct": round(max_dd, 3),
        "win_rate": round(win_rate * 100, 2),
        "trade_count": len(trades),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": profit_factor,
    }


def _monthly_returns(equity_curve: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not equity_curve:
        return []
    df = pd.DataFrame(equity_curve)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.set_index("timestamp")
    monthly = df["equity"].resample("ME").last().pct_change().dropna() * 100
    return [
        {"year": idx.year, "month": idx.month, "return_pct": round(float(val), 3)}
        for idx, val in monthly.items()
    ]


def _validation_gate(trades: list[dict[str, Any]], metrics: dict[str, Any]) -> dict[str, Any]:
    n = len(trades)
    # Floor for a minimally-trustworthy sample. Lowered 30 -> 15: the sharpe_ci
    # gate below already encodes small-sample uncertainty (its standard error
    # scales as 1/sqrt(n), so few trades -> wider CI -> lower bound fails on its
    # own). A flat 30-trade floor on top of that double-penalised legitimately
    # low-frequency strategies (a daily dual-momentum or squeeze that trades
    # ~20x but with a strong, statistically-significant Sharpe). 15 keeps out
    # the truly un-evaluable handful-of-trades cases while letting sound
    # low-frequency strategies through on their actual Sharpe confidence.
    min_trades = 15
    sample_pass = n >= min_trades

    # CRITICAL-5: the Lo (2002) standard error must be at the SAME frequency as
    # the Sharpe. metrics["sharpe_ratio"] is annualized, so compute the SE on
    # the PER-TRADE Sharpe (n = trade count) and annualize the whole CI by the
    # same factor — instead of mixing an annualized Sharpe with a per-trade n,
    # which shrank the SE and let the lower bound clear 0.25 unconditionally.
    sharpe = metrics.get("sharpe_ratio", 0) or 0
    sr_per_trade = metrics.get("sharpe_per_trade", sharpe) or 0
    ann_factor = metrics.get("sharpe_ann_factor", 1) or 1
    se_per_trade = math.sqrt((1 + 0.5 * sr_per_trade**2) / max(n, 1)) if n > 0 else 1
    sharpe_lower = (sr_per_trade - 1.96 * se_per_trade) * ann_factor
    sharpe_pass = sharpe_lower > 0.25

    max_dd = metrics.get("max_drawdown_pct", 100) or 100
    dd_pass = max_dd < 30

    return {
        "sample_size": {
            "pass": sample_pass,
            "value": n,
            "threshold": min_trades,
            "message": f"{n} trades vs min {min_trades}",
        },
        "sharpe_ci": {
            "pass": sharpe_pass,
            "value": round(sharpe_lower, 3),
            "threshold": 0.25,
            "message": f"95% CI lower bound: {sharpe_lower:.3f}",
        },
        "crisis_stress": {
            "pass": dd_pass,
            "value": round(max_dd, 2),
            "threshold": 30,
            "message": f"Max drawdown {max_dd:.1f}% (threshold 30%)",
        },
        "overall_pass": sample_pass and sharpe_pass and dd_pass,
    }
