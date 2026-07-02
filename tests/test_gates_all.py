from datetime import datetime, timezone
from pathlib import Path

from harness_core.engine.gates.all_gates import gate_all, write_gate_report
from harness_core.engine.walkforward.report import WalkForwardReport, WalkForwardWindow


def _wfr_pass():
    # Use varying returns so significance gate's autocorr-corrected t-stat is well-defined
    # (constant returns produce zero variance → t_stat = 0). 30 obs, mean ~0.00645/period.
    returns = [0.005 + 0.0001 * i for i in range(30)]
    return WalkForwardReport(windows=[WalkForwardWindow(
        train_start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        train_end=datetime(2024, 4, 1, tzinfo=timezone.utc),
        test_start=datetime(2024, 4, 1, tzinfo=timezone.utc),
        test_end=datetime(2024, 5, 1, tzinfo=timezone.utc),
        train_sharpe=1.2, test_sharpe=1.0, train_trades=50, test_trades=25,
        train_max_dd=0.05, test_max_dd=0.05,
        test_returns=returns,
    )])


def _clean_graph():
    return {
        "schema_version": 1,
        "nodes": [
            {"id": "sizing", "type": "sizing", "data": {"params": {"leverage": 2.0}}}
        ],
        "edges": [],
    }


def test_gate_all_pass_strategy(tmp_path):
    report = gate_all(graph=_clean_graph(), wfr=_wfr_pass(), strategy_id="test-1", cost_per_trade_bps=10.0)
    failures = [r for r in report.results if not r.passed]
    assert report.passed, f"Expected PASS but failed: {[(r.name, r.detail) for r in failures]}"
    assert len(report.results) == 6


def test_gate_all_fail_on_cost():
    wfr = _wfr_pass()
    wfr.windows[0].test_returns = [0.00001] * 30
    report = gate_all(graph=_clean_graph(), wfr=wfr, strategy_id="test-2", cost_per_trade_bps=10.0)
    cost_result = next(r for r in report.results if r.name == "costs")
    assert cost_result.passed is False


def test_write_gate_report(tmp_path):
    report = gate_all(graph=_clean_graph(), wfr=_wfr_pass(), strategy_id="test-3", cost_per_trade_bps=10.0)
    out = tmp_path / "GATE_REPORT.md"
    write_gate_report(report, out)
    assert out.exists()
    contents = out.read_text()
    assert "Gate Report" in contents
    assert "sample-size" in contents
    assert "costs" in contents
