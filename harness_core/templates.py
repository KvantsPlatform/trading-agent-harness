from __future__ import annotations

from typing import Any


def _node(id: str, type: str, x: float, y: float, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": id,
        "type": type,
        "position": {"x": x, "y": y},
        "data": {"params": params or {}},
    }


def _edge(id: str, source: str, sh: str, target: str, th: str) -> dict[str, Any]:
    return {"id": id, "source": source, "sourceHandle": sh, "target": target, "targetHandle": th}


MOMENTUM_CROSSOVER = {
    "id": "momentum-crossover",
    "name": "Momentum Crossover",
    "description": "EMA(12)/EMA(26) crossover with RSI(14) > 50 filter. 2% sizing, 3% stop, 6% take profit. BTC 4h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "4h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_ema_fast", "ema", 320, 100, {"period": 12, "source_field": "close"}),
            _node("n_ema_slow", "ema", 320, 260, {"period": 26, "source_field": "close"}),
            _node("n_rsi", "rsi", 320, 420, {"period": 14, "source_field": "close"}),
            _node("n_cross_up", "crossover", 600, 140, {"type": "cross_above"}),
            _node("n_cross_dn", "crossover", 600, 300, {"type": "cross_below"}),
            _node("n_rsi_thr", "threshold-cross", 600, 460, {"direction": "is_above", "level": 50}),
            _node("n_and_long", "and-gate", 880, 200),
            _node("n_entry_long", "entry-long", 1140, 200),
            _node("n_exit_long", "exit-long", 1140, 340),
            _node("n_size", "fixed-percentage", 1400, 260, {"size_pct": 20, "leverage": 3}),
            _node("n_stop", "stop-loss", 1660, 260, {"type": "fixed_pct", "distance": 3}),
            _node("n_tp", "take-profit", 1920, 260, {"type": "fixed_pct", "distance": 6}),
            _node("n_exec", "market-order", 2180, 260, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_ema_fast", "source"),
            _edge("e2", "n_price", "ohlcv", "n_ema_slow", "source"),
            _edge("e3", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e4", "n_ema_fast", "ema", "n_cross_up", "fast"),
            _edge("e5", "n_ema_slow", "ema", "n_cross_up", "slow"),
            _edge("e6", "n_ema_fast", "ema", "n_cross_dn", "fast"),
            _edge("e7", "n_ema_slow", "ema", "n_cross_dn", "slow"),
            _edge("e8", "n_rsi", "rsi", "n_rsi_thr", "value"),
            _edge("e9", "n_cross_up", "signal", "n_and_long", "a"),
            _edge("e10", "n_rsi_thr", "signal", "n_and_long", "b"),
            _edge("e11", "n_and_long", "result", "n_entry_long", "trigger"),
            _edge("e12", "n_cross_dn", "signal", "n_exit_long", "trigger"),
            _edge("e13", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e14", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e15", "n_size", "order", "n_stop", "order"),
            _edge("e16", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e17", "n_stop", "guarded", "n_tp", "order"),
            _edge("e18", "n_price", "ohlcv", "n_tp", "price"),
            _edge("e19", "n_tp", "guarded", "n_exec", "order"),
        ],
    },
}


MEAN_REVERSION = {
    "id": "mean-reversion",
    "name": "Mean Reversion",
    "description": "BB(20,2) lower band + RSI(14) < 30 entry. Exit at middle band. ATR sizing, 1.5% risk. BTC 1h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_bb", "bollinger-bands", 320, 200, {"period": 20, "std_dev": 2.0}),
            _node("n_rsi", "rsi", 320, 420, {"period": 14}),
            _node("n_atr", "atr", 320, 580, {"period": 14}),
            _node("n_bb_lower_cross", "crossover", 600, 140, {"type": "cross_below"}),
            _node("n_rsi_thr", "threshold-cross", 600, 420, {"direction": "is_below", "level": 30}),
            _node("n_and_long", "and-gate", 880, 280),
            _node("n_exit_mid", "crossover", 600, 580, {"type": "cross_above"}),
            _node("n_entry_long", "entry-long", 1140, 280),
            _node("n_exit_long", "exit-long", 1140, 580),
            _node("n_size", "atr-based-sizing", 1400, 320, {"risk_pct": 1.5, "atr_multiplier": 2.0, "leverage": 3}),
            _node("n_stop", "stop-loss", 1660, 320, {"type": "atr_based", "atr_multiplier": 2}),
            _node("n_exec", "market-order", 1920, 320, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_bb", "source"),
            _edge("e2", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e3", "n_price", "ohlcv", "n_atr", "source"),
            _edge("e4", "n_price", "ohlcv", "n_bb_lower_cross", "fast"),
            _edge("e5", "n_bb", "lower", "n_bb_lower_cross", "slow"),
            _edge("e6", "n_rsi", "rsi", "n_rsi_thr", "value"),
            _edge("e7", "n_bb_lower_cross", "signal", "n_and_long", "a"),
            _edge("e8", "n_rsi_thr", "signal", "n_and_long", "b"),
            _edge("e9", "n_and_long", "result", "n_entry_long", "trigger"),
            _edge("e10", "n_price", "ohlcv", "n_exit_mid", "fast"),
            _edge("e11", "n_bb", "middle", "n_exit_mid", "slow"),
            _edge("e12", "n_exit_mid", "signal", "n_exit_long", "trigger"),
            _edge("e13", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e14", "n_atr", "atr", "n_size", "atr"),
            _edge("e15", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e16", "n_size", "order", "n_stop", "order"),
            _edge("e17", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e18", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


RSI_BOUNCE = {
    "id": "rsi-bounce",
    "name": "RSI Bounce",
    "description": "Simple RSI(14) oversold long entry, overbought exit. 2% sizing, 3% SL, 6% TP. ETH 4h.",
    "asset": "ETH/USDT:USDT",
    "timeframe": "4h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "ETH/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_rsi", "rsi", 320, 200, {"period": 14}),
            _node("n_oversold", "threshold-cross", 600, 120, {"direction": "crosses_above", "level": 30}),
            _node("n_overbought", "threshold-cross", 600, 280, {"direction": "crosses_below", "level": 70}),
            _node("n_entry_long", "entry-long", 900, 120),
            _node("n_exit_long", "exit-long", 900, 280),
            _node("n_size", "fixed-percentage", 1180, 200, {"size_pct": 20, "leverage": 3}),
            _node("n_stop", "stop-loss", 1440, 200, {"type": "fixed_pct", "distance": 3}),
            _node("n_tp", "take-profit", 1700, 200, {"type": "fixed_pct", "distance": 6}),
            _node("n_exec", "market-order", 1960, 200, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_oversold", "value"),
            _edge("e3", "n_rsi", "rsi", "n_overbought", "value"),
            _edge("e4", "n_oversold", "signal", "n_entry_long", "trigger"),
            _edge("e5", "n_overbought", "signal", "n_exit_long", "trigger"),
            _edge("e6", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e7", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e8", "n_size", "order", "n_stop", "order"),
            _edge("e9", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e10", "n_stop", "guarded", "n_tp", "order"),
            _edge("e11", "n_price", "ohlcv", "n_tp", "price"),
            _edge("e12", "n_tp", "guarded", "n_exec", "order"),
        ],
    },
}


SMA_BREAKOUT = {
    "id": "sma-breakout",
    "name": "SMA Breakout",
    "description": "Close crosses SMA(50) long, crosses back short-exit. 2% sizing, 3% SL, 9% TP. SOL 4h.",
    "asset": "SOL/USDT:USDT",
    "timeframe": "4h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "SOL/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_sma", "sma", 320, 260, {"period": 50, "source_field": "close"}),
            _node("n_break_up", "crossover", 600, 140, {"type": "cross_above"}),
            _node("n_break_dn", "crossover", 600, 340, {"type": "cross_below"}),
            _node("n_entry_long", "entry-long", 900, 140),
            _node("n_exit_long", "exit-long", 900, 340),
            _node("n_size", "fixed-percentage", 1180, 240, {"size_pct": 20, "leverage": 3}),
            _node("n_stop", "stop-loss", 1440, 240, {"type": "fixed_pct", "distance": 3}),
            _node("n_tp", "take-profit", 1700, 240, {"type": "fixed_pct", "distance": 9}),
            _node("n_exec", "market-order", 1960, 240, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_sma", "source"),
            _edge("e2", "n_price", "ohlcv", "n_break_up", "fast"),
            _edge("e3", "n_sma", "sma", "n_break_up", "slow"),
            _edge("e4", "n_price", "ohlcv", "n_break_dn", "fast"),
            _edge("e5", "n_sma", "sma", "n_break_dn", "slow"),
            _edge("e6", "n_break_up", "signal", "n_entry_long", "trigger"),
            _edge("e7", "n_break_dn", "signal", "n_exit_long", "trigger"),
            _edge("e8", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e9", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e10", "n_size", "order", "n_stop", "order"),
            _edge("e11", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e12", "n_stop", "guarded", "n_tp", "order"),
            _edge("e13", "n_price", "ohlcv", "n_tp", "price"),
            _edge("e14", "n_tp", "guarded", "n_exec", "order"),
        ],
    },
}


BB_SQUEEZE_BREAKOUT = {
    "id": "bb-squeeze-breakout",
    "name": "BB Squeeze Breakout",
    "description": "BB(20,2) upper-band break with RSI > 55 filter. Mean-reversion exit at middle. BTC 1h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_bb", "bollinger-bands", 320, 200, {"period": 20, "std_dev": 2.0}),
            _node("n_rsi", "rsi", 320, 420, {"period": 14}),
            _node("n_break_up", "crossover", 600, 140, {"type": "cross_above"}),
            _node("n_rsi_gt", "threshold-cross", 600, 420, {"direction": "is_above", "level": 55}),
            _node("n_and_long", "and-gate", 900, 280),
            _node("n_mid_cross", "crossover", 600, 580, {"type": "cross_below"}),
            _node("n_entry_long", "entry-long", 1180, 280),
            _node("n_exit_long", "exit-long", 1180, 580),
            _node("n_size", "fixed-percentage", 1460, 320, {"size_pct": 20, "leverage": 3}),
            _node("n_stop", "stop-loss", 1720, 320, {"type": "fixed_pct", "distance": 2}),
            _node("n_exec", "market-order", 1980, 320, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_bb", "source"),
            _edge("e2", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e3", "n_price", "ohlcv", "n_break_up", "fast"),
            _edge("e4", "n_bb", "upper", "n_break_up", "slow"),
            _edge("e5", "n_rsi", "rsi", "n_rsi_gt", "value"),
            _edge("e6", "n_break_up", "signal", "n_and_long", "a"),
            _edge("e7", "n_rsi_gt", "signal", "n_and_long", "b"),
            _edge("e8", "n_and_long", "result", "n_entry_long", "trigger"),
            _edge("e9", "n_price", "ohlcv", "n_mid_cross", "fast"),
            _edge("e10", "n_bb", "middle", "n_mid_cross", "slow"),
            _edge("e11", "n_mid_cross", "signal", "n_exit_long", "trigger"),
            _edge("e12", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e13", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e14", "n_size", "order", "n_stop", "order"),
            _edge("e15", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e16", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


# ─────────────────────────────────────────────────────────────────
# Short and flip-direction templates.
#
# Reported bug: every previous template emitted only entry-long /
# exit-long. The catalog has entry-short and flip-position but no
# template showed the AI how to wire them. Result: AI-authored
# strategies were structurally biased toward long-only on every
# request, even when the user asked for "short the breakdown" or
# "trend following both ways".
#
# These templates fix the few-shot bias — they live alongside the
# long-only ones in ALL_TEMPLATES so the agent sees the patterns
# directly when browsing examples. MCP clients (Claude Desktop and
# similar) also serve the full ALL_TEMPLATES list as a reference, so
# this is also the surface that an MCP-driven authoring loop sees.
# ─────────────────────────────────────────────────────────────────


RSI_OVERBOUGHT_SHORT = {
    "id": "rsi-overbought-short",
    "name": "RSI Overbought Short",
    "description": "Short when RSI(14) crosses below 70 from overbought territory. Exit on RSI < 50 mean-reversion. ATR sizing, 2% stop. BTC 4h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "4h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_rsi", "rsi", 320, 200, {"period": 14, "source_field": "close"}),
            _node("n_atr", "atr", 320, 400, {"period": 14}),
            _node("n_rsi_drop", "threshold-cross", 600, 200, {"direction": "crosses_below", "level": 70}),
            _node("n_rsi_exit", "threshold-cross", 600, 400, {"direction": "crosses_below", "level": 50}),
            _node("n_entry_short", "entry-short", 880, 200),
            _node("n_exit_short", "exit-short", 880, 400),
            _node("n_size", "atr-based-sizing", 1140, 280, {"risk_pct": 1.5, "atr_multiplier": 2.0, "leverage": 2}),
            _node("n_stop", "stop-loss", 1400, 280, {"type": "fixed_pct", "distance": 2}),
            _node("n_tp", "take-profit", 1660, 280, {"type": "r_multiple", "r_multiple": 2}),
            _node("n_exec", "market-order", 1920, 280, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_price", "ohlcv", "n_atr", "source"),
            _edge("e3", "n_rsi", "rsi", "n_rsi_drop", "value"),
            _edge("e4", "n_rsi", "rsi", "n_rsi_exit", "value"),
            _edge("e5", "n_rsi_drop", "signal", "n_entry_short", "trigger"),
            _edge("e6", "n_rsi_exit", "signal", "n_exit_short", "trigger"),
            _edge("e7", "n_entry_short", "signal", "n_size", "signal"),
            _edge("e8", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e8a", "n_atr", "atr", "n_size", "atr"),
            _edge("e9", "n_size", "order", "n_stop", "order"),
            _edge("e10", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e11", "n_stop", "guarded", "n_tp", "order"),
            _edge("e12", "n_price", "ohlcv", "n_tp", "price"),
            _edge("e13", "n_tp", "guarded", "n_exec", "order"),
        ],
    },
}


EMA_TREND_FLIP = {
    "id": "ema-trend-flip",
    "name": "EMA Trend Flip (long & short)",
    "description": "Trend follower: long on EMA(20) > EMA(50) crossover, flip short on the reverse crossover. Always in market. 1.5% stop, ATR-based sizing. BTC 1h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_ema_fast", "ema", 320, 120, {"period": 20, "source_field": "close"}),
            _node("n_ema_slow", "ema", 320, 280, {"period": 50, "source_field": "close"}),
            _node("n_atr", "atr", 320, 440, {"period": 14}),
            _node("n_cross_up", "crossover", 600, 120, {"type": "cross_above"}),
            _node("n_cross_dn", "crossover", 600, 280, {"type": "cross_below"}),
            _node("n_flip", "flip-position", 880, 200),
            _node("n_size", "atr-based-sizing", 1140, 280, {"risk_pct": 1.0, "atr_multiplier": 2.5, "leverage": 2}),
            _node("n_stop", "stop-loss", 1400, 280, {"type": "fixed_pct", "distance": 1.5}),
            _node("n_exec", "market-order", 1660, 280, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_ema_fast", "source"),
            _edge("e2", "n_price", "ohlcv", "n_ema_slow", "source"),
            _edge("e3", "n_price", "ohlcv", "n_atr", "source"),
            _edge("e4", "n_ema_fast", "ema", "n_cross_up", "fast"),
            _edge("e5", "n_ema_slow", "ema", "n_cross_up", "slow"),
            _edge("e6", "n_ema_fast", "ema", "n_cross_dn", "fast"),
            _edge("e7", "n_ema_slow", "ema", "n_cross_dn", "slow"),
            _edge("e8", "n_cross_up", "signal", "n_flip", "long_trigger"),
            _edge("e9", "n_cross_dn", "signal", "n_flip", "short_trigger"),
            _edge("e10", "n_flip", "signal", "n_size", "signal"),
            _edge("e11", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e12", "n_atr", "atr", "n_size", "atr"),
            _edge("e13", "n_size", "order", "n_stop", "order"),
            _edge("e14", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e15", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


BB_UPPER_FADE_SHORT = {
    "id": "bb-upper-fade-short",
    "name": "Bollinger Upper Fade (Short)",
    "description": "Short ETH when price crosses above Bollinger upper band and RSI > 70 confirms overbought. Exit when RSI crosses below 50 toward neutral. 3% stop. ETH 1h.",
    "asset": "ETH/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "ETH/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_bb", "bollinger-bands", 320, 200, {"period": 20, "std_dev": 2.0}),
            _node("n_rsi", "rsi", 320, 420, {"period": 14, "source_field": "close"}),
            _node("n_break_up", "crossover", 600, 140, {"type": "cross_above"}),
            _node("n_rsi_ob", "threshold-cross", 600, 420, {"direction": "is_above", "level": 70}),
            _node("n_and_short", "and-gate", 900, 280),
            _node("n_rsi_exit", "threshold-cross", 600, 600, {"direction": "crosses_below", "level": 50}),
            _node("n_entry_short", "entry-short", 1180, 280),
            _node("n_exit_short", "exit-short", 1180, 600),
            _node("n_size", "fixed-percentage", 1460, 320, {"size_pct": 10, "leverage": 2}),
            _node("n_stop", "stop-loss", 1720, 320, {"type": "fixed_pct", "distance": 3}),
            _node("n_tp", "take-profit", 1980, 320, {"type": "r_multiple", "r_multiple": 1.5}),
            _node("n_exec", "market-order", 2240, 320, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_bb", "source"),
            _edge("e2", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e3", "n_price", "ohlcv", "n_break_up", "fast"),
            _edge("e4", "n_bb", "upper", "n_break_up", "slow"),
            _edge("e5", "n_rsi", "rsi", "n_rsi_ob", "value"),
            _edge("e6", "n_break_up", "signal", "n_and_short", "a"),
            _edge("e7", "n_rsi_ob", "signal", "n_and_short", "b"),
            _edge("e8", "n_and_short", "result", "n_entry_short", "trigger"),
            _edge("e9", "n_rsi", "rsi", "n_rsi_exit", "value"),
            _edge("e10", "n_rsi_exit", "signal", "n_exit_short", "trigger"),
            _edge("e11", "n_entry_short", "signal", "n_size", "signal"),
            _edge("e12", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e13", "n_size", "order", "n_stop", "order"),
            _edge("e14", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e15", "n_stop", "guarded", "n_tp", "order"),
            _edge("e16", "n_price", "ohlcv", "n_tp", "price"),
            _edge("e17", "n_tp", "guarded", "n_exec", "order"),
        ],
    },
}


MACD_HISTOGRAM_FLIP = {
    "id": "macd-histogram-flip",
    "name": "MACD Histogram Flip (long & short)",
    "description": "Bidirectional trend follower: flip long when MACD(12,26,9) histogram crosses above zero, flip short when it crosses below. Always in market. 2.5% stop, ATR-based sizing. SOL 1h.",
    "asset": "SOL/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "SOL/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_macd", "macd", 320, 200, {"fast": 12, "slow": 26, "signal": 9, "source_field": "close"}),
            _node("n_atr", "atr", 320, 440, {"period": 14}),
            _node("n_hist_up", "threshold-cross", 600, 120, {"direction": "crosses_above", "level": 0}),
            _node("n_hist_dn", "threshold-cross", 600, 280, {"direction": "crosses_below", "level": 0}),
            _node("n_flip", "flip-position", 880, 200),
            _node("n_size", "atr-based-sizing", 1140, 280, {"risk_pct": 1.0, "atr_multiplier": 2.5, "leverage": 2}),
            _node("n_stop", "stop-loss", 1400, 280, {"type": "fixed_pct", "distance": 2.5}),
            _node("n_exec", "market-order", 1660, 280, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_macd", "source"),
            _edge("e2", "n_price", "ohlcv", "n_atr", "source"),
            _edge("e3", "n_macd", "histogram", "n_hist_up", "value"),
            _edge("e4", "n_macd", "histogram", "n_hist_dn", "value"),
            _edge("e5", "n_hist_up", "signal", "n_flip", "long_trigger"),
            _edge("e6", "n_hist_dn", "signal", "n_flip", "short_trigger"),
            _edge("e7", "n_flip", "signal", "n_size", "signal"),
            _edge("e8", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e9", "n_atr", "atr", "n_size", "atr"),
            _edge("e10", "n_size", "order", "n_stop", "order"),
            _edge("e11", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e12", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


DONCHIAN_BREAKOUT_FLIP = {
    "id": "donchian-breakout-flip",
    "name": "Donchian Breakout Flip (long & short)",
    "description": "Classic Turtle-style breakout: flip long on 20-period Donchian high break, flip short on 20-period low break. Always in market. 2% stop, ATR-based sizing. BTC 4h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "4h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_donch", "donchian-channel", 320, 200, {"period": 20}),
            _node("n_atr", "atr", 320, 440, {"period": 14}),
            _node("n_break_up", "crossover", 600, 120, {"type": "cross_above"}),
            _node("n_break_dn", "crossover", 600, 280, {"type": "cross_below"}),
            _node("n_flip", "flip-position", 880, 200),
            _node("n_size", "atr-based-sizing", 1140, 280, {"risk_pct": 1.0, "atr_multiplier": 3.0, "leverage": 2}),
            _node("n_stop", "stop-loss", 1400, 280, {"type": "fixed_pct", "distance": 2}),
            _node("n_exec", "market-order", 1660, 280, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_donch", "source"),
            _edge("e2", "n_price", "ohlcv", "n_atr", "source"),
            _edge("e3", "n_price", "ohlcv", "n_break_up", "fast"),
            _edge("e4", "n_donch", "upper", "n_break_up", "slow"),
            _edge("e5", "n_price", "ohlcv", "n_break_dn", "fast"),
            _edge("e6", "n_donch", "lower", "n_break_dn", "slow"),
            _edge("e7", "n_break_up", "signal", "n_flip", "long_trigger"),
            _edge("e8", "n_break_dn", "signal", "n_flip", "short_trigger"),
            _edge("e9", "n_flip", "signal", "n_size", "signal"),
            _edge("e10", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e11", "n_atr", "atr", "n_size", "atr"),
            _edge("e12", "n_size", "order", "n_stop", "order"),
            _edge("e13", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e14", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


RSI_MEAN_REVERSION = {
    "id": "rsi-mean-reversion",
    "name": "RSI Mean Reversion",
    "description": "Buy when RSI(14) crosses below 30 (oversold). Sell when RSI crosses above 70 (overbought). 10% position size, 5% stop loss. BTC 1h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_rsi", "rsi", 320, 200, {"period": 14, "source_field": "close"}),
            _node("n_oversold", "threshold-cross", 600, 100, {"direction": "crosses_below", "level": 30}),
            _node("n_overbought", "threshold-cross", 600, 300, {"direction": "crosses_above", "level": 70}),
            _node("n_entry_long", "entry-long", 880, 100),
            _node("n_exit_long", "exit-long", 880, 300),
            _node("n_size", "fixed-percentage", 1140, 200, {"size_pct": 10, "leverage": 1}),
            _node("n_stop", "stop-loss", 1400, 200, {"type": "fixed_pct", "distance": 5}),
            _node("n_exec", "market-order", 1660, 200, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_oversold", "value"),
            _edge("e3", "n_rsi", "rsi", "n_overbought", "value"),
            _edge("e4", "n_oversold", "signal", "n_entry_long", "trigger"),
            _edge("e5", "n_overbought", "signal", "n_exit_long", "trigger"),
            _edge("e6", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e7", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e8", "n_size", "order", "n_stop", "order"),
            _edge("e9", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e10", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


BREAKOUT_TRADER = {
    "id": "breakout-trader",
    "name": "Breakout Trader",
    "description": "Buy when price crosses above the Supertrend line (trend breakout). ATR-based trailing stop. 10% size, 2x ATR trail. BTC 4h.",
    "asset": "BTC/USDT:USDT",
    "timeframe": "4h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "BTC/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_hh", "supertrend", 320, 200, {"period": 20, "multiplier": 3}),
            _node("n_breakout", "crossover", 600, 200, {"type": "cross_above"}),
            _node("n_entry_long", "entry-long", 880, 200),
            _node("n_size", "fixed-percentage", 1140, 200, {"size_pct": 10, "leverage": 1}),
            _node("n_stop", "stop-loss", 1400, 200, {"type": "trailing_atr", "atr_multiplier": 2}),
            _node("n_exec", "market-order", 1660, 200, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_hh", "source"),
            _edge("e2", "n_price", "ohlcv", "n_breakout", "fast"),
            _edge("e3", "n_hh", "supertrend", "n_breakout", "slow"),
            _edge("e4", "n_breakout", "signal", "n_entry_long", "trigger"),
            _edge("e5", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e6", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e7", "n_size", "order", "n_stop", "order"),
            _edge("e8", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e9", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


RANGE_GRID = {
    "id": "range-grid",
    "name": "Range Grid",
    "description": "Trade RSI oscillations in a range — buy at RSI 35, sell at RSI 65. Good for sideways markets. 10% size, 3% stop. ETH 1h.",
    "asset": "ETH/USDT:USDT",
    "timeframe": "1h",
    "graph_json": {
        "schema_version": "1.0.0",
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {"asset": "ETH/USDT:USDT", "timeframe": "1h", "exchange": "bybit"}),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_rsi", "rsi", 320, 200, {"period": 14, "source_field": "close"}),
            _node("n_low_band", "threshold-cross", 600, 100, {"direction": "crosses_below", "level": 35}),
            _node("n_high_band", "threshold-cross", 600, 300, {"direction": "crosses_above", "level": 65}),
            _node("n_entry_long", "entry-long", 880, 100),
            _node("n_exit_long", "exit-long", 880, 300),
            _node("n_size", "fixed-percentage", 1140, 200, {"size_pct": 10, "leverage": 1}),
            _node("n_stop", "stop-loss", 1400, 200, {"type": "fixed_pct", "distance": 3}),
            _node("n_exec", "market-order", 1660, 200, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_low_band", "value"),
            _edge("e3", "n_rsi", "rsi", "n_high_band", "value"),
            _edge("e4", "n_low_band", "signal", "n_entry_long", "trigger"),
            _edge("e5", "n_high_band", "signal", "n_exit_long", "trigger"),
            _edge("e6", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e7", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e8", "n_size", "order", "n_stop", "order"),
            _edge("e9", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e10", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


STOCK_SPY_SMA_CROSSOVER = {
    "id": "stock-spy-sma-crossover",
    "name": "SPY SMA Crossover (Stocks)",
    "description": "SPY daily: SMA(50) crosses above SMA(200) → entry long; crosses below → exit long. 100% equity sizing, no leverage. Alpaca paper.",
    "asset": "SPY",
    "timeframe": "1d",
    "graph_json": {
        "schema_version": "1.0.0",
        "metadata": {
            "asset_class": "stock",
            "venue": "alpaca",
            "symbols": ["SPY"],
            "timeframe": "1d",
            "data_source": "alpaca_market_data",
            "venue_suggestion": "alpaca",
        },
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {
                "symbol": "SPY",
                "asset": "SPY",
                "asset_class": "stock",
                "timeframe": "1d",
                "exchange": "alpaca",
                "feed": "iex",
                "adjustment": "all",
                "extended_hours": False,
            }),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_sma_fast", "sma", 320, 100, {"period": 50, "source_field": "close"}),
            _node("n_sma_slow", "sma", 320, 300, {"period": 200, "source_field": "close"}),
            _node("n_cross_up", "crossover", 600, 140, {"type": "cross_above"}),
            _node("n_cross_dn", "crossover", 600, 300, {"type": "cross_below"}),
            _node("n_entry_long", "entry-long", 900, 140),
            _node("n_exit_long", "exit-long", 900, 300),
            _node("n_size", "fixed-percentage", 1180, 220, {"size_pct": 100}),
            _node("n_stop", "stop-loss", 1440, 220, {"type": "fixed_pct", "distance": 3}),
            _node("n_exec", "market-order", 1700, 220, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_sma_fast", "source"),
            _edge("e2", "n_price", "ohlcv", "n_sma_slow", "source"),
            _edge("e3", "n_sma_fast", "sma", "n_cross_up", "fast"),
            _edge("e4", "n_sma_slow", "sma", "n_cross_up", "slow"),
            _edge("e5", "n_sma_fast", "sma", "n_cross_dn", "fast"),
            _edge("e6", "n_sma_slow", "sma", "n_cross_dn", "slow"),
            _edge("e7", "n_cross_up", "signal", "n_entry_long", "trigger"),
            _edge("e8", "n_cross_dn", "signal", "n_exit_long", "trigger"),
            _edge("e9", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e10", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e11", "n_size", "order", "n_stop", "order"),
            _edge("e12", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e13", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


STOCK_AAPL_RSI_MEAN_REVERSION = {
    "id": "stock-aapl-rsi-mean-reversion",
    "name": "AAPL RSI Mean Reversion (Stocks)",
    "description": "AAPL daily: buy when RSI(14) crosses below 30 (oversold), sell when RSI crosses above 70 (overbought). 20% sizing, no leverage. Alpaca paper.",
    "asset": "AAPL",
    "timeframe": "1d",
    "graph_json": {
        "schema_version": "1.0.0",
        "metadata": {
            "asset_class": "stock",
            "venue": "alpaca",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "data_source": "alpaca_market_data",
            "venue_suggestion": "alpaca",
        },
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {
                "symbol": "AAPL",
                "asset": "AAPL",
                "asset_class": "stock",
                "timeframe": "1d",
                "exchange": "alpaca",
                "feed": "iex",
                "adjustment": "all",
                "extended_hours": False,
            }),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_rsi", "rsi", 320, 200, {"period": 14, "source_field": "close"}),
            _node("n_oversold", "threshold-cross", 600, 100, {"direction": "crosses_below", "level": 30}),
            _node("n_overbought", "threshold-cross", 600, 300, {"direction": "crosses_above", "level": 70}),
            _node("n_entry_long", "entry-long", 900, 100),
            _node("n_exit_long", "exit-long", 900, 300),
            _node("n_size", "fixed-percentage", 1180, 200, {"size_pct": 20}),
            _node("n_stop", "stop-loss", 1440, 200, {"type": "fixed_pct", "distance": 3}),
            _node("n_exec", "market-order", 1700, 200, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_oversold", "value"),
            _edge("e3", "n_rsi", "rsi", "n_overbought", "value"),
            _edge("e4", "n_oversold", "signal", "n_entry_long", "trigger"),
            _edge("e5", "n_overbought", "signal", "n_exit_long", "trigger"),
            _edge("e6", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e7", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e8", "n_size", "order", "n_stop", "order"),
            _edge("e9", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e10", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


# Third template: Option A simplification.
# The plan listed momentum/rank-top-n/equal-weight node types that do not
# exist in the catalog. We substitute a dual-SMA trend-filter approach using
# only catalog nodes: SMA(63) and SMA(252) approximate 3-month and 12-month
# momentum on a daily bar. The golden-cross entry / death-cross exit gives
# the same long-term trend-following character as a momentum screener while
# remaining compilable. Template ID is kept as stock-sp500-momentum-multi to
# match the test's EXPECTED_STOCK_TEMPLATE_IDS set.
STOCK_SP500_MOMENTUM_MULTI = {
    "id": "stock-sp500-momentum-multi",
    "name": "SP500 Trend Momentum (Stocks)",
    "description": "SPY daily: dual SMA trend filter — SMA(63)/SMA(252) golden cross entry, death cross exit. Approximates 3-month vs 12-month momentum. 50% sizing, no leverage. Alpaca paper.",
    "asset": "SPY",
    "timeframe": "1d",
    "graph_json": {
        "schema_version": "1.0.0",
        "metadata": {
            "asset_class": "stock",
            "venue": "alpaca",
            "symbols": ["SPY"],
            "timeframe": "1d",
            "data_source": "alpaca_market_data",
            "venue_suggestion": "alpaca",
        },
        "nodes": [
            _node("n_price", "price-feed", 40, 200, {
                "symbol": "SPY",
                "asset": "SPY",
                "asset_class": "stock",
                "timeframe": "1d",
                "exchange": "alpaca",
                "feed": "iex",
                "adjustment": "all",
                "extended_hours": False,
            }),
            _node("n_portfolio", "portfolio-state", 40, 500),
            _node("n_sma_3m", "sma", 320, 100, {"period": 63, "source_field": "close"}),
            _node("n_sma_12m", "sma", 320, 300, {"period": 252, "source_field": "close"}),
            _node("n_cross_up", "crossover", 600, 140, {"type": "cross_above"}),
            _node("n_cross_dn", "crossover", 600, 300, {"type": "cross_below"}),
            _node("n_entry_long", "entry-long", 900, 140),
            _node("n_exit_long", "exit-long", 900, 300),
            _node("n_size", "fixed-percentage", 1180, 220, {"size_pct": 50}),
            _node("n_stop", "stop-loss", 1440, 220, {"type": "fixed_pct", "distance": 5}),
            _node("n_exec", "market-order", 1700, 220, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "n_price", "ohlcv", "n_sma_3m", "source"),
            _edge("e2", "n_price", "ohlcv", "n_sma_12m", "source"),
            _edge("e3", "n_sma_3m", "sma", "n_cross_up", "fast"),
            _edge("e4", "n_sma_12m", "sma", "n_cross_up", "slow"),
            _edge("e5", "n_sma_3m", "sma", "n_cross_dn", "fast"),
            _edge("e6", "n_sma_12m", "sma", "n_cross_dn", "slow"),
            _edge("e7", "n_cross_up", "signal", "n_entry_long", "trigger"),
            _edge("e8", "n_cross_dn", "signal", "n_exit_long", "trigger"),
            _edge("e9", "n_entry_long", "signal", "n_size", "signal"),
            _edge("e10", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e11", "n_size", "order", "n_stop", "order"),
            _edge("e12", "n_price", "ohlcv", "n_stop", "price"),
            _edge("e13", "n_stop", "guarded", "n_exec", "order"),
        ],
    },
}


ALL_TEMPLATES = [
    MOMENTUM_CROSSOVER,
    MEAN_REVERSION,
    RSI_BOUNCE,
    SMA_BREAKOUT,
    BB_SQUEEZE_BREAKOUT,
    RSI_OVERBOUGHT_SHORT,
    EMA_TREND_FLIP,
    BB_UPPER_FADE_SHORT,
    MACD_HISTOGRAM_FLIP,
    DONCHIAN_BREAKOUT_FLIP,
    RSI_MEAN_REVERSION,
    BREAKOUT_TRADER,
    RANGE_GRID,
    STOCK_SPY_SMA_CROSSOVER,
    STOCK_AAPL_RSI_MEAN_REVERSION,
    STOCK_SP500_MOMENTUM_MULTI,
]


def get_template(template_id: str) -> dict[str, Any] | None:
    for t in ALL_TEMPLATES:
        if t["id"] == template_id:
            return t
    return None
