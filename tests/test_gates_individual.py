from datetime import datetime, timezone

from harness_core.engine.gates.sample_size import gate_sample_size
from harness_core.engine.gates.costs import gate_costs
from harness_core.engine.gates.oos_gap import gate_oos_gap
from harness_core.engine.gates.lookahead import gate_lookahead
from harness_core.engine.gates.leverage import gate_leverage
from harness_core.engine.gates.significance import gate_significance
from harness_core.engine.walkforward.report import WalkForwardReport, WalkForwardWindow


def _wfr(test_sharpes=(1.0,), train_sharpes=None, trades_each=20, max_dd_each=0.10, returns_each=None):
    if train_sharpes is None:
        train_sharpes = test_sharpes
    if returns_each is None:
        returns_each = [0.001] * 30
    windows = []
    for ts, trs in zip(test_sharpes, train_sharpes):
        windows.append(WalkForwardWindow(
            train_start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            train_end=datetime(2024, 4, 1, tzinfo=timezone.utc),
            test_start=datetime(2024, 4, 1, tzinfo=timezone.utc),
            test_end=datetime(2024, 5, 1, tzinfo=timezone.utc),
            train_sharpe=trs,
            test_sharpe=ts,
            train_trades=trades_each * 2,
            test_trades=trades_each,
            train_max_dd=max_dd_each,
            test_max_dd=max_dd_each,
            test_returns=list(returns_each),
        ))
    return WalkForwardReport(windows=windows)


def test_gate_sample_size_pass():
    r = gate_sample_size(_wfr(trades_each=20), min_trades=20)
    assert r.passed is True


def test_gate_sample_size_fail():
    r = gate_sample_size(_wfr(trades_each=5), min_trades=20)
    assert r.passed is False
    assert r.remediation is not None


def test_gate_costs_pass():
    wfr = _wfr(returns_each=[0.005] * 30)  # 50 bps avg
    r = gate_costs(wfr, cost_per_trade_bps=10.0, min_ratio=3.0)
    assert r.passed is True


def test_gate_costs_fail():
    wfr = _wfr(returns_each=[0.001] * 30)
    r = gate_costs(wfr, cost_per_trade_bps=10.0, min_ratio=3.0)
    assert r.passed is False
    assert "cost" in r.remediation.lower() or "fee" in r.remediation.lower()


def test_gate_oos_gap_pass():
    r = gate_oos_gap(_wfr(test_sharpes=(1.0, 1.1), train_sharpes=(1.2, 1.3)), max_sharpe_gap=0.5)
    assert r.passed is True


def test_gate_oos_gap_fail_overfit():
    r = gate_oos_gap(_wfr(test_sharpes=(0.3,), train_sharpes=(2.0,)), max_sharpe_gap=0.5)
    assert r.passed is False


def test_gate_lookahead_clean_graph_pass():
    graph = {"schema_version": 1, "nodes": [
        {"id": "ema1", "type": "ema", "data": {"params": {"period": 14, "input_offset": 0}}},
    ], "edges": []}
    r = gate_lookahead(graph)
    assert r.passed is True


def test_gate_lookahead_negative_offset_fail():
    graph = {"schema_version": 1, "nodes": [
        {"id": "leaky", "type": "ema", "data": {"params": {"period": 14, "input_offset": -1}}},
    ], "edges": []}
    r = gate_lookahead(graph)
    assert r.passed is False
    assert "leaky" in r.detail or "input_offset" in r.detail.lower()


def test_gate_leverage_pass():
    graph = {"schema_version": 1, "nodes": [{"id": "size", "type": "sizing", "data": {"params": {"leverage": 2.0}}}], "edges": []}
    r = gate_leverage(graph, _wfr(max_dd_each=0.20), cap=100.0)
    assert r.passed is True


def test_gate_leverage_fail():
    graph = {"schema_version": 1, "nodes": [{"id": "size", "type": "sizing", "data": {"params": {"leverage": 5.0}}}], "edges": []}
    r = gate_leverage(graph, _wfr(max_dd_each=0.30), cap=100.0)
    assert r.passed is False


def test_gate_significance_pass():
    wfr = _wfr(returns_each=[0.001] * 500 + [0.002] * 500)
    r = gate_significance(wfr, min_t_stat=2.0)
    assert r.passed is True


def test_gate_significance_fail_noisy():
    import numpy as np
    rng = np.random.default_rng(0)
    noisy = list(rng.normal(0.0, 0.01, 100))
    wfr = _wfr(returns_each=noisy)
    r = gate_significance(wfr, min_t_stat=2.0)
    assert r.passed is False
