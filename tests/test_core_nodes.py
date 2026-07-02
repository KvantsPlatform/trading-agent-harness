from __future__ import annotations

import pytest

from harness_core.compiler.compiler import compile_graph
from harness_core.compiler.sandbox import SandboxError, validate_formula
from harness_core.compiler.validator import ValidationError, validate_graph
from harness_core.engine.backtest import run_backtest


def _node(id: str, type: str, x: float, y: float, params=None):
    return {"id": id, "type": type, "position": {"x": x, "y": y}, "data": {"params": params or {}}}


def _edge(id: str, src: str, sh: str, tgt: str, th: str):
    return {"id": id, "source": src, "sourceHandle": sh, "target": tgt, "targetHandle": th}


def _macd_strategy() -> dict:
    return {
        "schema_version": "1.0.0",
        "nodes": [
            _node("p", "price-feed", 0, 0, {"asset": "BTC/USDT:USDT", "timeframe": "4h", "exchange": "bybit"}),
            _node("port", "portfolio-state", 0, 200),
            _node("macd", "macd", 200, 0, {"fast": 12, "slow": 26, "signal": 9}),
            _node("cross", "crossover", 400, 0, {"type": "cross_above"}),
            _node("entry", "entry-long", 600, 0),
            _node("size", "fixed-percentage", 800, 0, {"size_pct": 2, "leverage": 1}),
            _node("sl", "stop-loss", 1000, 0, {"type": "fixed_pct", "distance": 3}),
            _node("tp", "take-profit", 1200, 0, {"type": "fixed_pct", "distance": 6}),
            _node("exec", "market-order", 1400, 0, {"slippage_bps": 5}),
        ],
        "edges": [
            _edge("e1", "p", "ohlcv", "macd", "source"),
            _edge("e2", "macd", "macd_line", "cross", "fast"),
            _edge("e3", "macd", "signal_line", "cross", "slow"),
            _edge("e4", "cross", "signal", "entry", "trigger"),
            _edge("e5", "entry", "signal", "size", "signal"),
            _edge("e6", "port", "portfolio", "size", "portfolio"),
            _edge("e7", "size", "order", "sl", "order"),
            _edge("e8", "p", "ohlcv", "sl", "price"),
            _edge("e9", "sl", "guarded", "tp", "order"),
            _edge("e10", "p", "ohlcv", "tp", "price"),
            _edge("e11", "tp", "guarded", "exec", "order"),
        ],
    }


def test_macd_strategy_compiles_and_backtests() -> None:
    graph = _macd_strategy()
    validate_graph(graph)
    compiled = compile_graph(graph, strategy_id="macd-test")
    assert any(i["type"] == "macd" for i in compiled.indicators)
    res = run_backtest(compiled, start_date="2024-01-01", end_date="2024-04-01", initial_capital=10_000)
    assert res.status == "ok"


def test_formula_node_validates_at_save() -> None:
    graph = _macd_strategy()
    graph["nodes"].append(_node("f", "formula", 200, 200, {"expression": "(a + b) / 2"}))
    graph["edges"].append(_edge("ef1", "macd", "macd_line", "f", "a"))
    graph["edges"].append(_edge("ef2", "macd", "signal_line", "f", "b"))
    validate_graph(graph)


def test_formula_rejects_unsafe() -> None:
    graph = _macd_strategy()
    graph["nodes"].append(_node("f", "formula", 200, 200, {"expression": "__import__('os').system('ls')"}))
    graph["edges"].append(_edge("ef1", "macd", "macd_line", "f", "a"))
    with pytest.raises(ValidationError) as exc:
        validate_graph(graph)
    assert exc.value.code == "INVALID_PARAMETER"


def test_trailing_stop_satisfies_risk_requirement() -> None:
    graph = _macd_strategy()
    for n in graph["nodes"]:
        if n["id"] == "sl":
            n["type"] = "trailing-stop"
            n["data"]["params"] = {"trail_pct": 2, "activation_pct": 1}
    validate_graph(graph)


def test_sandbox_directly() -> None:
    validate_formula("max(a, b) - min(c, d)")
    with pytest.raises(SandboxError):
        validate_formula("a.real")
