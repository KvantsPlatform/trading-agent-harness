from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harness_core.compiler.compiler import CompiledStrategy, var_name


@dataclass
class PineExport:
    pine_script: str
    warnings: list[str]
    unsupported_nodes: list[str]


class PineTranspileError(Exception):
    pass


def _pine_id(node_id: str, suffix: str) -> str:
    """Pine Script identifier — must match `_safe_var(var_name(node_id, suffix))` exactly.

    var_name() in compiler.py uses double underscore between node and handle:
        f"{node_id.replace('-', '_')}__{handle_id}"
    so we replicate that form so declarations and references resolve.
    """
    safe = node_id.replace("-", "_").replace(".", "_")
    return f"k_{safe}__{suffix}"


def _safe_var(var: str | None) -> str | None:
    if not var:
        return None
    return "k_" + var.replace("-", "_").replace(".", "_")


def transpile_to_pine(
    compiled: CompiledStrategy,
    *,
    strategy_name: str = "Kvants Strategy",
    commission_pct: float | None = None,
    slippage_bps: float | None = None,
) -> PineExport:
    """Convert a CompiledStrategy IR into a Pine Script v6 strategy.

    The Pine script targets the chart's current symbol — the asset/timeframe
    on the price-feed node is informational only. Position sizing translates
    to `strategy.percent_of_equity`. Stop-loss / take-profit attach to entries
    via `strategy.exit()`.

    Parameters
    ----------
    commission_pct
        Percentage commission rate to wire into Pine's `strategy(...,
        commission_value=...)`. When ``None`` (the default), the live
        all-in effective taker fee is used — the base exchange taker plus the
        Hyperliquid builder fee — i.e. the same per-trade haircut the Kvants
        backtester charges, so the exported Pine backtest is not fee-blind.
    slippage_bps
        Slippage in basis points. Pine's native `strategy(slippage=N)`
        uses symbol ticks, not bps, and `syminfo.mintick` varies wildly
        between TradingView symbols (for example BTCUSDT perps vs
        BTCUSD spot). To avoid catastrophic symbol-dependent fills, the
        exporter models bps slippage as an additional per-side percentage
        cost inside `commission_value` and keeps Pine tick slippage at 0.
        If `None`, we look for a `market-order` execution node and pull
        `params.slippage_bps` from there.
    """
    warnings: list[str] = []
    unsupported: list[str] = []

    # Default the commission to the live all-in taker fee (exchange taker +
    # Hyperliquid builder fee) so the exported Pine backtest charges what a
    # live deployment actually pays.
    if commission_pct is None:
        from harness_core.engine.fees import taker_fee_pct

        commission_pct = taker_fee_pct()

    if not compiled.price_feeds:
        raise PineTranspileError("Strategy has no price-feed node")
    if not compiled.signals:
        raise PineTranspileError("Strategy has no signal nodes")
    if not any(r["type"] == "stop-loss" or r["type"] == "trailing-stop" for r in compiled.risk):
        raise PineTranspileError("Strategy has no stop-loss")
    if compiled.funding_feeds:
        # Funding rate is a perp-specific cashflow with no TradingView/Pine data
        # source. A funding-driven strategy (e.g. fade-extreme-funding) can't be
        # reproduced in Pine — reject cleanly instead of emitting a script that
        # references an undeclared funding variable.
        raise PineTranspileError(
            "Strategy uses a funding-rate feed, which has no Pine/TradingView "
            "equivalent — funding-based strategies can't be exported to Pine."
        )

    feed = compiled.price_feeds[0]
    asset = feed["params"].get("asset", "BTC/USDT:USDT")
    timeframe = feed["params"].get("timeframe", "4h")
    exchange = feed["params"].get("exchange", "binance")
    sizing = compiled.sizing[0] if compiled.sizing else None
    sl_cfg = next((r for r in compiled.risk if r["type"] == "stop-loss"), None)
    tp_cfg = next((r for r in compiled.risk if r["type"] == "take-profit"), None)
    trail_cfg = next((r for r in compiled.risk if r["type"] == "trailing-stop"), None)
    time_exit_cfg = next((r for r in compiled.risk if r["type"] == "time-exit"), None)
    max_exposure_cfg = next((r for r in compiled.risk if r["type"] == "max-exposure"), None)

    # Detect nodes that compile cleanly into the engine's IR but have
    # NO Pine equivalent. Pine output proceeds without them; we warn
    # loudly at the top so the user sees the mismatch immediately
    # instead of after debugging a divergent TradingView backtest.
    pine_unsupported_types = {
        # Engine-only risk rules (need Python-side state we can't express)
        "max-drawdown-limit", "max-positions",
        # LLM-driven sanity check — Pine has no LLM access at all
        "llm-decision-review",
    }
    unsupported_present: list[tuple[str, str]] = []  # (node_id, type)
    for bucket in (
        compiled.indicators, compiled.conditions, compiled.logic_gates,
        compiled.signals, compiled.sizing, compiled.risk, compiled.execution,
    ):
        for n in bucket:
            if n.get("type") in pine_unsupported_types:
                unsupported_present.append((n.get("id", "?"), n["type"]))

    sizing_pct, sizing_lev = _sizing_params(sizing)
    # Pine's margin_long/short controls maximum allowable leverage on
    # entries. We translate the user's `leverage` param into a margin
    # requirement (1× = 100% margin, 2× = 50%, etc.) so `strategy.entry`
    # can route a notional > 100% of equity. Pre-fix, leverage was
    # silently dropped — Pine effectively ran every strategy at 1× even
    # when the canvas said 5×, materially under-sizing positions vs the
    # Kvants backtester.
    margin_pct = max(1.0, 100.0 / float(sizing_lev or 1))

    # Slippage: Kvants uses basis points per side. Pine's native
    # `strategy(slippage=N)` uses symbol ticks, and the same `N` can mean
    # $50 on one BTC chart and $5,000 on another. Encode bps slippage as
    # an extra percent commission cost instead; this preserves total
    # cost parity without distorting stop/TP/reversal fills.
    if slippage_bps is None:
        for ex in compiled.execution:
            if ex.get("type") == "market-order":
                raw = ex.get("params", {}).get("slippage_bps")
                if raw is not None:
                    try:
                        slippage_bps = float(raw)
                    except (TypeError, ValueError):
                        pass
                break
    slippage_cost_pct = (float(slippage_bps) / 100.0) if slippage_bps is not None and slippage_bps > 0 else 0.0
    pine_commission_pct = float(commission_pct) + slippage_cost_pct
    slippage_ticks = 0

    lines: list[str] = []
    lines.append("// @version=6")
    lines.append(f'// Generated by Kvants Strategy Studio')
    lines.append(f'// Original asset: {asset}  Original timeframe: {timeframe}  Original exchange: {exchange}')
    lines.append(f'// Apply this script on the same asset/timeframe in TradingView for parity.')
    lines.append('//')
    lines.append('// PARITY CAVEATS — Pine simulates an IDEALISED market; the Kvants')
    lines.append('// backtester models live-trading frictions Pine ignores. Expect')
    lines.append('// trade-count and PnL differences from each of:')
    lines.append('//   * Data source — Pine uses the chart\'s feed (likely Binance);')
    lines.append(f'//     Kvants requested {exchange} and may have fallen back to a')
    lines.append('//     different venue if the API was blocked (see audit panel).')
    lines.append('//   * Slippage — Pine tick slippage is disabled here because ticks are')
    lines.append('//     symbol-specific; configured bps slippage is folded into commission.')
    lines.append('//   * Funding — Pine ignores it; Kvants charges per funding interval.')
    lines.append('//   * Fill model — Pine market entries fill next bar by default,')
    lines.append('//     while Kvants overlays next-bar-open execution with live fees.')
    lines.append('//   * Same-bar re-entry — Pine processes orders sequentially within')
    lines.append('//     a bar (SL hits → enter on same bar); Kvants waits one bar.')
    lines.append('// Pine results are usually MORE optimistic per-trade and HIGHER trade')
    lines.append('// count than the Kvants backtester. Treat Pine as a sanity check, not')
    lines.append('// a fidelity reference — the backtester is the authoritative source.')
    lines.append('')

    # Loud top warning for unsupported node types so the user spots
    # the mismatch the moment they paste this into TradingView,
    # not after running a backtest that ignored those nodes.
    if unsupported_present:
        lines.append('// ⚠ ⚠ ⚠ NODES OMITTED FROM PINE EXPORT ⚠ ⚠ ⚠')
        lines.append('// Your strategy uses these nodes which Pine cannot represent:')
        for nid, ntype in unsupported_present:
            note = _unsupported_node_note(ntype)
            lines.append(f'//   - {ntype} (id={nid}) — {note}')
            warnings.append(f'Node {nid} ({ntype}) omitted: {note}')
            unsupported.append(f"{ntype}:{nid}")
        lines.append('// The Pine output below ignores these nodes — its results will')
        lines.append('// diverge from the Kvants backtester in any window where they')
        lines.append('// would have changed behaviour.')
        lines.append('')
    # Document the slippage/commission plumbing so the user can sanity
    # check it against the Kvants backtester config without diffing JSON.
    if slippage_bps is not None and slippage_bps > 0:
        lines.append(
            f'// Slippage: {slippage_bps:g} bps per side is modeled as '
            f'{slippage_cost_pct:g}% extra commission, not Pine tick slippage.'
        )
        lines.append(
            '// Pine native slippage is left at 0 because one tick means '
            'different dollar amounts on different TradingView BTC symbols.'
        )
    else:
        lines.append('// Slippage: 0 (not configured on the market-order node).')
    lines.append(
        f'// Commission: {commission_pct:g}% fee + {slippage_cost_pct:g}% slippage = '
        f'{pine_commission_pct:g}% per side.'
    )
    lines.append(
        f'strategy("{strategy_name}", overlay=true, '
        f'initial_capital=10000, '
        f'default_qty_type=strategy.percent_of_equity, '
        f'default_qty_value={_size_pct_for_default(sizing)}, '
        f'commission_type=strategy.commission.percent, commission_value={pine_commission_pct:g}, '
        f'slippage={slippage_ticks}, '
        f'margin_long={margin_pct}, margin_short={margin_pct}, '
        f'process_orders_on_close=false, calc_on_every_tick=false)'
    )
    lines.append('')

    feed_close = "close"
    feed_open = "open"
    feed_high = "high"
    feed_low = "low"

    # Emit declarations for every price-feed node so downstream references
    # to `k_<id>__ohlcv` (used when nodes consume ohlcv→scalar) resolve to `close`.
    for pf in compiled.price_feeds:
        lines.append(f'{_pine_id(pf["id"], "ohlcv")} = close')
    if compiled.price_feeds:
        lines.append('')

    # constant-value nodes — declare each as a Pine var. Engine stores
    # these in `compiled.constants` as a dict keyed by `var_name(id, "value")`.
    # Mirror that here so downstream nodes that consume the constant
    # (formula a/b/c/d wires, threshold-cross value_var, etc.) resolve.
    if compiled.constants:
        lines.append('// === CONSTANTS ===')
        for var_key, value in compiled.constants.items():
            # var_key already has the "node_id__handle" form; prepend k_
            lines.append(f'k_{var_key} = {float(value)}')
        lines.append('')

    for n in compiled.indicators:
        nid = n["id"]
        params = n.get("params", {})
        t = n["type"]
        sf = params.get("source_field", "close")
        src_expr = {"close": "close", "open": "open", "high": "high", "low": "low", "volume": "volume"}.get(sf, "close")

        if t == "sma":
            lines.append(f'{_pine_id(nid, "sma")} = ta.sma({src_expr}, {int(params.get("period", 20))})')
        elif t == "ema":
            lines.append(f'{_pine_id(nid, "ema")} = ta.ema({src_expr}, {int(params.get("period", 12))})')
        elif t == "rsi":
            lines.append(f'{_pine_id(nid, "rsi")} = ta.rsi({src_expr}, {int(params.get("period", 14))})')
        elif t == "roc":
            lines.append(f'{_pine_id(nid, "roc")} = ta.roc({src_expr}, {int(params.get("period", 14))})')
        elif t == "vwma":
            lines.append(f'{_pine_id(nid, "vwma")} = ta.vwma({src_expr}, {int(params.get("period", 20))})')
        elif t == "cci":
            # Engine uses TP=hlc3 + 0.015 mean-deviation → ta.cci(hlc3, n) matches.
            lines.append(f'{_pine_id(nid, "cci")} = ta.cci(hlc3, {int(params.get("period", 20))})')
        elif t == "mfi":
            # Engine = standard MFI on hlc3·volume → ta.mfi(hlc3, n).
            lines.append(f'{_pine_id(nid, "mfi")} = ta.mfi(hlc3, {int(params.get("period", 14))})')
        elif t == "williams-r":
            # Engine: ((hh-close)/(hh-ll))*-100 == 100*(close-hh)/(hh-ll). Compute
            # from highest/lowest (ta.wpr isn't in the linter's function set).
            _wp = int(params.get("period", 14))
            _wb = _pine_id(nid, "wr")
            lines.append(f'{_wb}_hh = ta.highest(high, {_wp})')
            lines.append(f'{_wb}_ll = ta.lowest(low, {_wp})')
            lines.append(f'{_pine_id(nid, "williams_r")} = 100 * (close - {_wb}_hh) / ({_wb}_hh - {_wb}_ll + 1e-9)')
        elif t == "linear-regression":
            # value = ta.linreg(src,n,0) (regression endpoint); slope = endpoint(0)-endpoint(1)
            # which equals the OLS per-bar slope the engine computes.
            _lp = int(params.get("period", 20))
            _lb = _pine_id(nid, "lr")
            lines.append(f'{_lb}_v0 = ta.linreg({src_expr}, {_lp}, 0)')
            lines.append(f'{_lb}_v1 = ta.linreg({src_expr}, {_lp}, 1)')
            lines.append(f'{_pine_id(nid, "value")} = {_lb}_v0')
            lines.append(f'{_pine_id(nid, "slope")} = {_lb}_v0 - {_lb}_v1')
        elif t == "momentum":
            lines.append(f'{_pine_id(nid, "momentum")} = ta.mom({src_expr}, {int(params.get("period", 10))})')
        elif t == "wma":
            lines.append(f'{_pine_id(nid, "wma")} = ta.wma({src_expr}, {int(params.get("period", 20))})')
        elif t == "rma":
            lines.append(f'{_pine_id(nid, "rma")} = ta.rma({src_expr}, {int(params.get("period", 14))})')
        elif t == "standard-deviation":
            lines.append(f'{_pine_id(nid, "std_dev")} = ta.stdev({src_expr}, {int(params.get("period", 20))})')
        elif t == "tema":
            # Pine has no ta.tema — compute TEMA = 3*EMA - 3*EMA(EMA) + EMA(EMA(EMA)).
            _tp = int(params.get("period", 20))
            _tb = _pine_id(nid, "tema")
            lines.append(f'{_tb}_e1 = ta.ema({src_expr}, {_tp})')
            lines.append(f'{_tb}_e2 = ta.ema({_tb}_e1, {_tp})')
            lines.append(f'{_tb}_e3 = ta.ema({_tb}_e2, {_tp})')
            lines.append(f'{_pine_id(nid, "tema")} = 3 * {_tb}_e1 - 3 * {_tb}_e2 + {_tb}_e3')
        elif t == "hma":
            lines.append(f'{_pine_id(nid, "hma")} = ta.hma({src_expr}, {int(params.get("period", 20))})')
        elif t == "highest-lowest":
            # Engine computes BOTH outputs from one source_field (default "high").
            _hl_sf = params.get("source_field", "high")
            _hl_src = {"close": "close", "open": "open", "high": "high", "low": "low"}.get(_hl_sf, "high")
            _hp = int(params.get("period", 14))
            lines.append(f'{_pine_id(nid, "highest")} = ta.highest({_hl_src}, {_hp})')
            lines.append(f'{_pine_id(nid, "lowest")} = ta.lowest({_hl_src}, {_hp})')
        elif t == "dema":
            # Pine has no ta.dema built-in — compute DEMA = 2*EMA - EMA(EMA).
            _dlen = int(params.get("period", 12))
            _e1 = _pine_id(nid, "dema_e1")
            lines.append(f'{_e1} = ta.ema({src_expr}, {_dlen})')
            lines.append(f'{_pine_id(nid, "dema")} = 2 * {_e1} - ta.ema({_e1}, {_dlen})')
        elif t == "atr":
            lines.append(f'{_pine_id(nid, "atr")} = ta.atr({int(params.get("period", 14))})')
        elif t == "bollinger-bands":
            base = _pine_id(nid, "bb")
            length = int(params.get("period", 20))
            mult = float(params.get("std_dev", 2.0))
            lines.append(f'[{base}_middle, {base}_upper, {base}_lower] = ta.bb(close, {length}, {mult})')
            lines.append(f'{_pine_id(nid, "upper")} = {base}_upper')
            lines.append(f'{_pine_id(nid, "middle")} = {base}_middle')
            lines.append(f'{_pine_id(nid, "lower")} = {base}_lower')
            lines.append(f'{_pine_id(nid, "width")} = ({base}_upper - {base}_lower) / nz({base}_middle, 1)')
        elif t == "keltner-channel":
            # Match the engine (strategy.py): EMA basis + SMA-of-true-range bands
            # (NOT Wilder's ta.atr — engine uses a simple mean of TR).
            ema_p = int(params.get("ema_period", 20))
            atr_p = int(params.get("atr_period", 10))
            mult = float(params.get("multiplier", 1.5))
            base = _pine_id(nid, "kc")
            lines.append(f'{base}_mid = ta.ema({src_expr}, {ema_p})')
            lines.append(f'{base}_atr = ta.sma(ta.tr(true), {atr_p})')
            lines.append(f'{_pine_id(nid, "middle")} = {base}_mid')
            lines.append(f'{_pine_id(nid, "upper")} = {base}_mid + {mult} * {base}_atr')
            lines.append(f'{_pine_id(nid, "lower")} = {base}_mid - {mult} * {base}_atr')
        elif t == "macd":
            fast = int(params.get("fast", 12))
            slow = int(params.get("slow", 26))
            signal = int(params.get("signal", 9))
            base = _pine_id(nid, "macd")
            lines.append(f'[{base}_line, {base}_signal, {base}_hist] = ta.macd(close, {fast}, {slow}, {signal})')
            lines.append(f'{_pine_id(nid, "macd_line")} = {base}_line')
            lines.append(f'{_pine_id(nid, "signal_line")} = {base}_signal')
            lines.append(f'{_pine_id(nid, "histogram")} = {base}_hist')
        elif t == "stochastic":
            kp = int(params.get("k_period", 14))
            dp = int(params.get("d_period", 3))
            base = _pine_id(nid, "stoch")
            lines.append(f'{base}_k = ta.stoch(close, high, low, {kp})')
            lines.append(f'{_pine_id(nid, "k")} = {base}_k')
            lines.append(f'{_pine_id(nid, "d")} = ta.sma({base}_k, {dp})')
        elif t == "adx":
            period = int(params.get("period", 14))
            base = _pine_id(nid, "dmi")
            lines.append(f'[{base}_plusDI, {base}_minusDI, {base}_adx] = ta.dmi({period}, {period})')
            lines.append(f'{_pine_id(nid, "adx")} = {base}_adx')
            lines.append(f'{_pine_id(nid, "plus_di")} = {base}_plusDI')
            lines.append(f'{_pine_id(nid, "minus_di")} = {base}_minusDI')
        elif t == "vwap":
            lines.append(f'{_pine_id(nid, "vwap")} = ta.vwap(hlc3)')
        elif t == "obv":
            lines.append(f'{_pine_id(nid, "obv")} = ta.obv')
        elif t == "volume-sma":
            period = int(params.get("period", 20))
            base = _pine_id(nid, "vsma")
            lines.append(f'{base}_avg = ta.sma(volume, {period})')
            lines.append(f'{_pine_id(nid, "vol_sma")} = {base}_avg')
            lines.append(f'{_pine_id(nid, "vol_ratio")} = volume / nz({base}_avg, 1)')
        elif t == "realised-volatility":
            window = int(params.get("window", 30))
            annualise = bool(params.get("annualise", True))
            base = _pine_id(nid, "rv")
            lines.append(f'{base}_ret = close[1] != 0 ? close / close[1] - 1 : 0.0')
            lines.append(
                f'{_pine_id(nid, "vol")} = ta.stdev({base}_ret, {window})'
                f'{" * math.sqrt(365 * 24 / 4)" if annualise else ""}'
            )
        elif t == "signal-strength":
            src = _safe_var(n.get("value_var")) or "0.0"
            mode = params.get("mode", "absdev_from_mid")
            out = _pine_id(nid, "strength")
            if mode == "rolling_zscore":
                lookback = int(params.get("lookback", 20))
                base = _pine_id(nid, "strength")
                lines.append(f'{base}_mean = ta.sma({src}, {lookback})')
                lines.append(f'{base}_sd = ta.stdev({src}, {lookback})')
                lines.append(f'{base}_z = math.abs({src} - {base}_mean) / math.max({base}_sd, 1e-9)')
                lines.append(f'{out} = math.min(nz({base}_z / 3.0, 0.0), 1.0)')
            else:
                mid = float(params.get("mid", 50))
                max_dev = float(params.get("max_deviation", 50)) or 1.0
                lines.append(f'{out} = math.min(math.abs({src} - {mid}) / {max_dev}, 1.0)')
        elif t == "supertrend":
            period = int(params.get("period", 10))
            mult = float(params.get("multiplier", 3.0))
            base = _pine_id(nid, "st")
            lines.append(f'[{base}_line, {base}_dir] = ta.supertrend({mult}, {period})')
            lines.append(f'{_pine_id(nid, "supertrend")} = {base}_line')
            lines.append(f'{_pine_id(nid, "direction")} = {base}_dir < 0')
        elif t == "donchian-channel":
            period = int(params.get("period", 20))
            base = _pine_id(nid, "donch")
            lines.append(f'{base}_upper = ta.highest(high, {period})')
            lines.append(f'{base}_lower = ta.lowest(low, {period})')
            lines.append(f'{_pine_id(nid, "upper")} = {base}_upper')
            lines.append(f'{_pine_id(nid, "lower")} = {base}_lower')
            lines.append(f'{_pine_id(nid, "middle")} = ({base}_upper + {base}_lower) / 2')
        elif t == "formula":
            expr = params.get("expression", "(a - b) / (a + b)")
            a = _safe_var(n.get("a_var")) or "0.0"
            b = _safe_var(n.get("b_var")) or "0.0"
            c = _safe_var(n.get("c_var")) or "0.0"
            d = _safe_var(n.get("d_var")) or "0.0"
            pine_expr = expr
            for src, dst in [("a", a), ("b", b), ("c", c), ("d", d)]:
                pine_expr = _replace_identifier(pine_expr, src, dst)
            for fn in ["sqrt", "log", "exp", "sin", "cos"]:
                pine_expr = _replace_identifier(pine_expr, fn, f"math.{fn}")
            lines.append(f'{_pine_id(nid, "result")} = {pine_expr}')
        elif t == "donchian-channel":
            period = int(params.get("period", 20))
            base = _pine_id(nid, "donch")
            lines.append(f'{base}_upper = ta.highest(high, {period})')
            lines.append(f'{base}_lower = ta.lowest(low, {period})')
            lines.append(f'{_pine_id(nid, "upper")} = {base}_upper')
            lines.append(f'{_pine_id(nid, "lower")} = {base}_lower')
            lines.append(f'{_pine_id(nid, "middle")} = ({base}_upper + {base}_lower) / 2')
        else:
            unsupported.append(f"indicator:{t}")
            warnings.append(f"Indicator type '{t}' not supported in Pine Script — output will be 0")
            lines.append(f'{_pine_id(nid, "out")} = 0.0')

    lines.append('')

    for n in compiled.conditions:
        nid = n["id"]
        params = n.get("params", {})
        t = n["type"]

        if t == "threshold-cross":
            v = _safe_var(n.get("value_var"))
            if not v:
                continue
            level = float(params.get("level", 50))
            direction = params.get("direction", "crosses_above")
            if direction == "crosses_above":
                expr = f"ta.crossover({v}, {level})"
            elif direction == "crosses_below":
                expr = f"ta.crossunder({v}, {level})"
            elif direction == "is_above":
                expr = f"{v} > {level}"
            else:
                expr = f"{v} < {level}"
            lines.append(f'{_pine_id(nid, "signal")} = {expr}')

        elif t == "crossover":
            f = _safe_var(n.get("fast_var"))
            s = _safe_var(n.get("slow_var"))
            if not (f and s):
                continue
            ctype = params.get("type", "cross_above")
            fn = "ta.crossover" if ctype == "cross_above" else "ta.crossunder"
            lines.append(f'{_pine_id(nid, "signal")} = {fn}({f}, {s})')

        elif t == "compare":
            a = _safe_var(n.get("a_var"))
            b = _safe_var(n.get("b_var"))
            if not (a and b):
                continue
            op = params.get("operator", ">")
            pine_op = "==" if op == "==" else op
            lines.append(f'{_pine_id(nid, "signal")} = {a} {pine_op} {b}')

        elif t == "range-check":
            v = _safe_var(n.get("value_var"))
            if not v:
                continue
            lo = float(params.get("min_value", 30))
            hi = float(params.get("max_value", 70))
            lines.append(f'{_pine_id(nid, "in_range")} = {v} >= {lo} and {v} <= {hi}')
            lines.append(f'{_pine_id(nid, "out_of_range")} = {v} < {lo} or {v} > {hi}')

        elif t == "time-filter":
            hs = int(params.get("hour_start", 0))
            he = int(params.get("hour_end", 23))
            if hs <= he:
                expr = f"hour >= {hs} and hour <= {he}"
            else:
                expr = f"hour >= {hs} or hour <= {he}"
            lines.append(f'{_pine_id(nid, "active")} = {expr}')

        elif t == "cooldown":
            trig = _safe_var(n.get("trigger_var"))
            if not trig:
                continue
            bars = int(params.get("bars", 5))
            base = _pine_id(nid, "cd")
            lines.append(f'var int {base}_left = 0')
            lines.append(f'{base}_fire = {trig} and {base}_left == 0')
            lines.append(f'{base}_left := {base}_fire ? {bars} : math.max({base}_left - 1, 0)')
            lines.append(f'{_pine_id(nid, "filtered")} = {base}_fire')

        elif t == "confirmation":
            sig = _safe_var(n.get("signal_var"))
            if not sig:
                continue
            bars = int(params.get("bars", 3))
            base = _pine_id(nid, "conf")
            lines.append(f'{base}_count = math.sum({sig} ? 1 : 0, {bars})')
            lines.append(f'{_pine_id(nid, "confirmed")} = {base}_count == {bars}')

        elif t == "slope":
            # Engine: rising = value > value[bars]; falling = value < value[bars].
            v = _safe_var(n.get("value_var"))
            if not v:
                continue
            sb = int(params.get("bars", 3))
            lines.append(f'{_pine_id(nid, "rising")} = {v} > {v}[{sb}]')
            lines.append(f'{_pine_id(nid, "falling")} = {v} < {v}[{sb}]')

        elif t == "consecutive-bars":
            # Engine: running count of consecutive bars where trigger is true,
            # reset to 0 on a false bar; reached = count >= threshold.
            trig = _safe_var(n.get("trigger_var"))
            if not trig:
                continue
            thr = int(params.get("threshold", 3))
            cnt = _pine_id(nid, "count")
            lines.append(f'{cnt} = 0.0')
            lines.append(f'{cnt} := {trig} ? nz({cnt}[1]) + 1 : 0')
            lines.append(f'{_pine_id(nid, "reached")} = {cnt} >= {thr}')

        else:
            unsupported.append(f"condition:{t}")
            warnings.append(f"Condition type '{t}' not supported")

    lines.append('')

    for n in compiled.logic_gates:
        nid = n["id"]
        t = n["type"]
        inputs = n.get("inputs", {})
        if t == "not-gate":
            v = _safe_var(inputs.get("signal"))
            if v:
                lines.append(f'{_pine_id(nid, "inverted")} = not {v}')
            continue
        vals = [_safe_var(v) for v in inputs.values() if v]
        if not vals:
            continue
        if t == "and-gate":
            lines.append(f'{_pine_id(nid, "result")} = ' + " and ".join(vals))
        elif t == "or-gate":
            lines.append(f'{_pine_id(nid, "result")} = ' + " or ".join(vals))
        elif t == "majority":
            threshold = int(n.get("params", {}).get("threshold", 2))
            sum_expr = " + ".join(f"({v} ? 1 : 0)" for v in vals)
            lines.append(f'{_pine_id(nid, "result")} = ({sum_expr}) >= {threshold}')

    lines.append('')

    long_entry_triggers: list[str] = []
    short_entry_triggers: list[str] = []
    long_exit_triggers: list[str] = []
    short_exit_triggers: list[str] = []
    # flip-position uses XOR semantics in the engine: both triggers
    # firing simultaneously results in NO entry (ambiguous direction).
    # We track them separately and OR them into the aggregated entry
    # triggers via an explicit XOR expression below — matching what
    # CompiledKvantsStrategy._check_entries does.
    flip_long_trig: str | None = None
    flip_short_trig: str | None = None

    for sig in compiled.signals:
        if sig["type"] == "flip-position":
            lt = _safe_var(sig.get("long_trigger_var"))
            st = _safe_var(sig.get("short_trigger_var"))
            if lt:
                flip_long_trig = lt
            if st:
                flip_short_trig = st
            continue
        v = _safe_var(sig.get("trigger_var"))
        if not v:
            continue
        if sig["action"] == "entry" and sig["direction"] == "long":
            long_entry_triggers.append(v)
        elif sig["action"] == "entry" and sig["direction"] == "short":
            short_entry_triggers.append(v)
        elif sig["action"] == "exit" and sig["direction"] == "long":
            long_exit_triggers.append(v)
        elif sig["action"] == "exit" and sig["direction"] == "short":
            short_exit_triggers.append(v)

    # Render flip-position triggers with XOR semantics so a bar where
    # BOTH triggers fire simultaneously produces NO entry (matching
    # the engine's `if fire_long and not fire_short: ... elif
    # fire_short and not fire_long: ...` branch).
    flip_long_expr = (
        f"({flip_long_trig} and not {flip_short_trig})"
        if flip_long_trig and flip_short_trig
        else (flip_long_trig if flip_long_trig else None)
    )
    flip_short_expr = (
        f"({flip_short_trig} and not {flip_long_trig})"
        if flip_long_trig and flip_short_trig
        else (flip_short_trig if flip_short_trig else None)
    )
    long_entry_combined = list(long_entry_triggers)
    if flip_long_expr:
        long_entry_combined.append(flip_long_expr)
    short_entry_combined = list(short_entry_triggers)
    if flip_short_expr:
        short_entry_combined.append(flip_short_expr)
    bidirectional_entries = bool(long_entry_combined and short_entry_combined)

    lines.append('// === SIGNAL AGGREGATION ===')
    lines.append(f'k_enter_long = ' + (" or ".join(long_entry_combined) or "false"))
    lines.append(f'k_enter_short = ' + (" or ".join(short_entry_combined) or "false"))
    lines.append(f'k_exit_long = ' + (" or ".join(long_exit_triggers) or "false"))
    lines.append(f'k_exit_short = ' + (" or ".join(short_exit_triggers) or "false"))
    lines.append('')

    sl_distance_pct, sl_atr_var, sl_atr_mult = _stop_params(sl_cfg, compiled)
    tp_distance_pct, tp_r_mult, tp_type = _tp_params(tp_cfg)
    use_atr_stop = sl_atr_var is not None and sl_atr_mult is not None

    lines.append('// === RISK PARAMETERS ===')
    if use_atr_stop:
        lines.append(f'k_stop_dist_pct = ({sl_atr_mult} * {sl_atr_var}) / close')
    else:
        lines.append(f'k_stop_dist_pct = {sl_distance_pct}')

    if tp_cfg is None:
        lines.append('k_tp_dist_pct = 0.0')
    elif tp_type == "r_multiple":
        lines.append(f'k_tp_dist_pct = k_stop_dist_pct * {tp_r_mult}')
    else:
        lines.append(f'k_tp_dist_pct = {tp_distance_pct}')

    lines.append('')

    # Sizing is emitted as an explicit `qty=` whenever possible. Pine's
    # `default_qty_value` does not multiply by margin/leverage; the Kvants
    # engine does. Dynamic qty keeps fixed %, ATR, fixed amount, volatility
    # target, and max-exposure caps aligned with the backtester.
    use_atr_sizing = (
        sizing is not None and sizing.get("type") == "atr-based-sizing"
    )
    use_fixed_pct_sizing = sizing is not None and sizing.get("type") == "fixed-percentage"
    use_fixed_amount_sizing = sizing is not None and sizing.get("type") == "fixed-amount"
    use_vol_target_sizing = sizing is not None and sizing.get("type") == "volatility-target"
    entry_qty_var: str | None = None

    max_exposure_pct = (
        float(max_exposure_cfg["params"].get("max_gross_pct", 100))
        if max_exposure_cfg is not None
        else None
    )

    def _append_notional_cap(raw_var: str, capped_var: str) -> None:
        if max_exposure_pct is None:
            lines.append(f'{capped_var} = {raw_var}')
        else:
            lines.append(f'k_max_gross_pct = {max_exposure_pct}')
            lines.append(f'{capped_var} = math.min({raw_var}, strategy.equity * (k_max_gross_pct / 100))')

    if use_atr_sizing:
        risk_pct_val = float(sizing["params"].get("risk_pct", 1.5))
        leverage_val = int(sizing["params"].get("leverage", 1))
        lines.append('// === ATR-BASED SIZING (per-bar qty matching Kvants engine) ===')
        lines.append(f'k_risk_pct = {risk_pct_val}')
        lines.append(f'k_leverage = {leverage_val}')
        lines.append('k_total_loss_pct = k_stop_dist_pct + 0.002  // +20bps fee buffer (engine parity)')
        lines.append('k_risk_budget = strategy.equity * (k_risk_pct / 100)')
        lines.append('k_notional_raw = math.min(k_risk_budget / k_total_loss_pct, strategy.equity * k_leverage)')
        _append_notional_cap('k_notional_raw', 'k_notional')
        lines.append('k_atr_qty = k_notional / close')
        entry_qty_var = 'k_atr_qty'
        lines.append('')

    elif use_fixed_pct_sizing:
        params = sizing["params"]
        size_pct_val = float(params.get("size_pct", 2))
        leverage_val = int(params.get("leverage", 1))
        strength_var = _safe_var(sizing.get("strength_var"))
        min_factor = float(params.get("min_size_factor", 1.0)) if strength_var else 1.0
        lines.append('// === FIXED-% SIZING (notional = equity × size_pct × leverage) ===')
        lines.append(f'k_size_pct = {size_pct_val}')
        lines.append(f'k_leverage = {leverage_val}')
        if strength_var:
            lines.append(f'k_strength = math.max(0.0, math.min(1.0, nz({strength_var}, 1.0)))')
            lines.append(f'k_conviction_mult = {min_factor} + (1.0 - {min_factor}) * k_strength')
        else:
            lines.append('k_conviction_mult = 1.0')
        lines.append('k_notional_raw = strategy.equity * (k_size_pct / 100) * k_leverage * k_conviction_mult')
        _append_notional_cap('k_notional_raw', 'k_notional')
        lines.append('k_fixed_qty = k_notional / close')
        entry_qty_var = 'k_fixed_qty'
        lines.append('')

    elif use_fixed_amount_sizing:
        params = sizing["params"]
        amount_val = float(params.get("amount_usd", 1000))
        lines.append('// === FIXED-AMOUNT SIZING (notional = configured USD amount) ===')
        lines.append(f'k_amount_usd = {amount_val}')
        lines.append('k_notional_raw = k_amount_usd')
        _append_notional_cap('k_notional_raw', 'k_notional')
        lines.append('k_fixed_amount_qty = k_notional / close')
        entry_qty_var = 'k_fixed_amount_qty'
        lines.append('')

    elif use_vol_target_sizing:
        params = sizing["params"]
        target_vol_val = float(params.get("target_vol", 20)) / 100
        leverage_val = int(params.get("leverage", 1))
        vol_var = _safe_var(sizing.get("volatility_var"))
        lines.append('// === VOLATILITY-TARGET SIZING (notional = equity × target_vol / realised_vol) ===')
        lines.append(f'k_target_vol = {target_vol_val}')
        lines.append(f'k_leverage = {leverage_val}')
        if vol_var:
            lines.append(f'k_realised_vol = nz({vol_var}, 0.0)')
            lines.append('k_vol_scale = k_realised_vol > 0 ? math.max(0.0, math.min(k_target_vol / k_realised_vol, k_leverage)) : 0.0')
            lines.append('k_notional_raw = strategy.equity * k_vol_scale')
        else:
            lines.append('k_notional_raw = 0.0  // volatility-target has no volatility input')
            warnings.append("volatility-target sizing has no volatility input; Pine qty is forced to 0")
            unsupported.append("volatility-target:missing-volatility-input")
        _append_notional_cap('k_notional_raw', 'k_notional')
        lines.append('k_vol_target_qty = k_notional / close')
        entry_qty_var = 'k_vol_target_qty'
        lines.append('')

    # Trailing stop. Pine's `strategy.exit` accepts `trail_points` /
    # `trail_offset` directly, so we feed `k_trail_pct` (a fraction)
    # through to a percentage-of-price trail. Without this, the
    # transpiler used to declare `k_trail_pct` and never reference it,
    # which silently turned trailing stops off in the exported Pine.
    has_trail = trail_cfg is not None
    if has_trail:
        trail_pct = float(trail_cfg["params"].get("trail_pct", 2)) / 100
        lines.append(f'k_trail_pct = {trail_pct}')

    lines.append('// === ENTRY STATE ===')
    lines.append('// Declared at script scope with explicit types. Pre-fix, these')
    lines.append('// lived inside `if k_enter_long` blocks and tripped Pine v6')
    lines.append('// error CE10097 ("Type Inference") because the type couldn\'t')
    lines.append('// be inferred from a conditional-only assignment.')
    lines.append('var float long_entry_price = na')
    lines.append('var float long_stop = na')
    lines.append('var float long_tp = na')
    lines.append('var float short_entry_price = na')
    lines.append('var float short_stop = na')
    lines.append('var float short_tp = na')

    lines.append('')
    lines.append('// === ENTRIES ===')
    if bidirectional_entries:
        lines.append('// Parity rule: bidirectional Kvants strategies reverse on an')
        lines.append('// opposite entry/flip signal. Pine strategy.entry() reverses by')
        lines.append('// default too, so we only block same-side pyramiding here.')
        long_position_gate = 'strategy.position_size <= 0'
        short_position_gate = 'strategy.position_size >= 0'
    else:
        lines.append('// Parity rule: one-way Kvants strategies only open a new position')
        lines.append('// when the portfolio is strictly flat.')
        long_position_gate = 'strategy.position_size == 0'
        short_position_gate = 'strategy.position_size == 0'
    long_entry_call = (
        f'strategy.entry("Long", strategy.long, qty={entry_qty_var})'
        if entry_qty_var
        else 'strategy.entry("Long", strategy.long)'
    )
    lines.append(f'if k_enter_long and {long_position_gate}')
    lines.append('    long_entry_price := close')
    lines.append('    long_stop := long_entry_price * (1 - k_stop_dist_pct)')
    lines.append('    long_tp := long_entry_price * (1 + k_tp_dist_pct)')
    lines.append(f'    {long_entry_call}')
    long_exit = _build_exit_call(
        label="Long",
        from_entry="Long",
        stop_var="long_stop",
        tp_var="long_tp" if tp_cfg is not None else None,
        trail_pct_var="k_trail_pct" if has_trail else None,
        is_long=True,
    )
    lines.append(f'    {long_exit}')

    lines.append('')
    short_entry_call = (
        f'strategy.entry("Short", strategy.short, qty={entry_qty_var})'
        if entry_qty_var
        else 'strategy.entry("Short", strategy.short)'
    )
    lines.append(f'if k_enter_short and {short_position_gate}')
    lines.append('    short_entry_price := close')
    lines.append('    short_stop := short_entry_price * (1 + k_stop_dist_pct)')
    lines.append('    short_tp := short_entry_price * (1 - k_tp_dist_pct)')
    lines.append(f'    {short_entry_call}')
    short_exit = _build_exit_call(
        label="Short",
        from_entry="Short",
        stop_var="short_stop",
        tp_var="short_tp" if tp_cfg is not None else None,
        trail_pct_var="k_trail_pct" if has_trail else None,
        is_long=False,
    )
    lines.append(f'    {short_exit}')

    lines.append('')
    lines.append('if k_exit_long and strategy.position_size > 0')
    lines.append('    strategy.close("Long", comment="exit signal")')
    lines.append('if k_exit_short and strategy.position_size < 0')
    lines.append('    strategy.close("Short", comment="exit signal")')

    # time-exit risk node — close after N bars. Engine implements this
    # in _manage_position via the time_cfgs check; Pine equivalent is
    # a bar-counter incremented while in position, force-close on cap.
    if time_exit_cfg is not None:
        max_bars = int(time_exit_cfg["params"].get("max_bars", 24))
        lines.append('')
        lines.append('// === TIME EXIT (engine parity: close after N bars) ===')
        lines.append('var int k_bars_in_position = 0')
        lines.append('if strategy.position_size != 0')
        lines.append('    k_bars_in_position := k_bars_in_position + 1')
        lines.append('else')
        lines.append('    k_bars_in_position := 0')
        lines.append(f'if k_bars_in_position >= {max_bars}')
        lines.append('    strategy.close_all(comment="time exit")')

    # max-exposure — runtime cap on notional. This is applied above when
    # the exported sizing type has an explicit qty formula.
    if max_exposure_cfg is not None:
        max_gross = float(max_exposure_cfg["params"].get("max_gross_pct", 100))
        lines.append('')
        lines.append('// === MAX EXPOSURE ===')
        lines.append(
            f'// Engine caps notional at {max_gross:.0f}% of equity; Pine '
            f'applies the same cap in the sizing formula when qty= is emitted.'
        )

    # limit-order execution — Pine has limit orders via
    # `strategy.entry(..., limit=X)` but for parity with the engine's
    # market-fill behaviour we treat both market and limit as market
    # (process_orders_on_close already approximates this). Surface a
    # note when limit-order is used so the user knows.
    has_limit_order = any(e.get("type") == "limit-order" for e in compiled.execution)
    if has_limit_order:
        lines.append('')
        lines.append('// === LIMIT ORDER NOTE ===')
        lines.append('// Strategy uses limit-order. Pine output uses strategy.entry()')
        lines.append('// without an explicit limit price (effectively a market fill at')
        lines.append('// bar close). Limit-order semantics in the Kvants engine differ')
        lines.append('// minimally on most strategies — fills match within slippage.')

    lines.append('')
    lines.append('// === PLOTS ===')
    lines.append('plotshape(k_enter_long, title="Long entry", style=shape.triangleup, location=location.belowbar, color=color.green, size=size.tiny)')
    lines.append('plotshape(k_enter_short, title="Short entry", style=shape.triangledown, location=location.abovebar, color=color.red, size=size.tiny)')

    if warnings:
        lines.append('')
        lines.append('// === KVANTS NOTES ===')
        for w in warnings:
            lines.append(f'// {w}')

    return PineExport(
        pine_script="\n".join(lines) + "\n",
        warnings=warnings,
        unsupported_nodes=unsupported,
    )


def _build_exit_call(
    *,
    label: str,
    from_entry: str,
    stop_var: str,
    tp_var: str | None,
    trail_pct_var: str | None,
    is_long: bool,
) -> str:
    """Render a `strategy.exit(...)` call with stop / TP / trailing-stop.

    Pine v6 accepts `trail_price` + `trail_offset` for trailing stops on
    `strategy.exit`. We translate `k_trail_pct` (fraction) into a price
    point that is `trail_pct * close` away from the current bar — the
    standard percentage-trail recipe for the v5/v6 API.

    The previous transpiler declared `k_trail_pct` but never referenced
    it in `strategy.exit`, so trailing stops were silently disabled in
    every exported Pine — a real bug for any strategy with a
    trailing-stop node on the canvas.
    """
    args = [f'"{label}"', f'from_entry="{from_entry}"', f"stop={stop_var}"]
    if tp_var is not None:
        args.append(f"limit={tp_var}")
    if trail_pct_var is not None:
        # `trail_price` activates the trail at the current price; `trail_offset`
        # is the distance the price must move against the trail (in mintick
        # units). We approximate via a fraction of the close.
        if is_long:
            args.append(f"trail_price=close")
        else:
            args.append(f"trail_price=close")
        args.append(f"trail_offset=close * {trail_pct_var} / syminfo.mintick")
    return f"strategy.exit({', '.join(args)})"


def _replace_identifier(text: str, name: str, replacement: str) -> str:
    """Replace `name` only when it occurs as a whole identifier."""
    import re

    return re.sub(rf"\b{re.escape(name)}\b", replacement, text)


def _size_pct_for_default(sizing: dict[str, Any] | None) -> float:
    if sizing is None:
        return 100.0
    params = sizing["params"]
    if sizing["type"] == "fixed-percentage":
        return float(params.get("size_pct", 2))
    if sizing["type"] == "atr-based-sizing":
        return float(params.get("risk_pct", 1.5)) * 50
    return 100.0


def _sizing_params(sizing: dict[str, Any] | None) -> tuple[float, int]:
    if sizing is None:
        return 100.0, 1
    params = sizing["params"]
    leverage = int(params.get("leverage", 1))
    if sizing["type"] == "fixed-percentage":
        return float(params.get("size_pct", 2)), leverage
    return 100.0, leverage


def _stop_params(
    sl_cfg: dict[str, Any] | None,
    compiled: CompiledStrategy,
) -> tuple[float, str | None, float | None]:
    if sl_cfg is None:
        return 0.03, None, None
    params = sl_cfg["params"]
    if params.get("type", "fixed_pct") == "atr_based":
        atr_vars = [k for k in (var_name(i["id"], "atr") for i in compiled.indicators if i["type"] == "atr")]
        if atr_vars:
            return 0.0, "k_" + atr_vars[0].replace("-", "_"), float(params.get("atr_multiplier", 2))
    return float(params.get("distance", 3)) / 100, None, None


def _tp_params(tp_cfg: dict[str, Any] | None) -> tuple[float, float, str]:
    if tp_cfg is None:
        return 0.0, 0.0, "fixed_pct"
    params = tp_cfg["params"]
    tp_type = params.get("type", "fixed_pct")
    if tp_type == "r_multiple":
        return 0.0, float(params.get("r_multiple", 2)), "r_multiple"
    return float(params.get("distance", 6)) / 100, 0.0, "fixed_pct"


def _reference_price_for_asset(asset: str) -> float:
    """Static price estimate for converting bps → ticks at export time.

    Pine's `strategy(slippage=N)` requires a compile-time constant int,
    so we can't read `close` at export time. We approximate using the
    asset name. Wildly off-scale assets (memecoins, low-priced tokens)
    will need the user to adjust `slippage=` manually — we document the
    assumption in a Pine comment above the `strategy()` call.

    Returns USD-equivalent price. Defaults to 100 (a middle-of-the-road
    altcoin price) for any unrecognised symbol.
    """
    base = asset.split("/")[0].upper() if "/" in asset else asset.upper()
    # Strip exchange suffix and perpetual annotations.
    base = base.split(":")[0]
    return {
        "BTC": 100_000.0, "XBT": 100_000.0,
        "ETH": 3_000.0,
        "SOL": 200.0,
        "BNB": 600.0,
        "AVAX": 40.0,
        "ADA": 0.5,
        "DOT": 7.0,
        "MATIC": 1.0,
        "LINK": 20.0,
        "DOGE": 0.15,
        "XRP": 0.6,
        "LTC": 80.0,
        "ATOM": 10.0,
        "ARB": 1.0,
        "OP": 2.0,
        "NEAR": 5.0,
        "APT": 10.0,
        "SUI": 1.0,
    }.get(base, 100.0)


def _unsupported_node_note(ntype: str) -> str:
    """Human-readable explanation of why a node type can't go into Pine.

    Each note ends with the specific divergence to expect so the user
    can decide whether to live with it or remove the node before
    relying on the Pine output for parity testing.
    """
    return {
        "max-drawdown-limit": (
            "needs persistent equity-peak tracking + a halt flag the Kvants "
            "engine maintains across bars; Pine's strategy.risk.* helpers "
            "have different semantics. Use TradingView's built-in max-DD "
            "warning instead and rely on Kvants for live enforcement"
        ),
        "max-positions": (
            "Pine's default pyramiding=0 already enforces one position per "
            "strategy direction (matching the engine's behaviour) — this node "
            "is informational in Pine and adds no Pine-side gate"
        ),
        "llm-decision-review": (
            "Pine has no network access — the LLM call can't happen inside "
            "a TradingView script. Live decisions ARE LLM-reviewed; Pine "
            "backtests are NOT, so PnL/trade counts will diverge"
        ),
    }.get(ntype, f"unsupported node type {ntype!r}")
