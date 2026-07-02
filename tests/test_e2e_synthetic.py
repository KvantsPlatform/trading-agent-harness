"""Smoke test: template graph -> validate -> compile -> synthetic backtest.

Uses the seeded synthetic OHLCV generator (KVANTS_FORCE_SYNTHETIC=1, set in
conftest) so the whole loop runs offline and deterministically.
"""
from __future__ import annotations

import pytest

pytest.importorskip("nautilus_trader")

from harness_core import api
from harness_core.compiler.compiler import compile_graph
from harness_core.templates import ALL_TEMPLATES, get_template

START = "2024-01-01"
END = "2024-01-31"


def _template_graph() -> dict:
    template = get_template("momentum-crossover")
    assert template is not None, "momentum-crossover template missing"
    return template["graph_json"]


def test_templates_present():
    assert len(ALL_TEMPLATES) >= 10
    assert all("graph_json" in t and "id" in t for t in ALL_TEMPLATES)


def test_template_validates_and_compiles():
    graph = _template_graph()
    result = api.validate_graph_request(graph)
    assert result["ok"], f"template failed validation: {result['errors']}"

    compiled = compile_graph(graph, strategy_id="e2e-test")
    assert compiled is not None


def test_template_synthetic_backtest_metrics_present(minimal_runnable_graph):
    req = api.BacktestRequest(
        graph_json=minimal_runnable_graph,
        start_date=START,
        end_date=END,
        initial_capital=10_000.0,
    )
    payload = api.run_backtest(req)

    assert payload["status"] == "ok", f"backtest failed: {payload}"
    metrics = payload["metrics"]
    assert isinstance(metrics, dict) and metrics, "metrics block missing/empty"
    # Core result surfaces the orchestration is expected to attach.
    assert "window_adjustment" in payload
    assert payload["window_adjustment"]["was_trimmed"] is False
    assert "zero_trade_diagnosis" in payload
    assert isinstance(payload["equity_curve"], list)
    assert isinstance(payload["trades"], list)


def test_synthetic_backtest_is_deterministic(minimal_runnable_graph):
    req = api.BacktestRequest(
        graph_json=minimal_runnable_graph,
        start_date=START,
        end_date=END,
    )
    first = api.run_backtest(req)
    second = api.run_backtest(req)
    assert first["metrics"] == second["metrics"]
    assert len(first["trades"]) == len(second["trades"])
