from datetime import datetime, timezone

from harness_core.engine.gates.base import GateResult, GateReport


def test_gate_result_basic():
    r = GateResult(name="sample-size", passed=True, detail="47 OOS trades", metric={"trades": 47})
    assert r.passed is True
    assert r.remediation is None


def test_gate_report_all_passed_true():
    results = [
        GateResult(name="a", passed=True, detail="ok", metric={}),
        GateResult(name="b", passed=True, detail="ok", metric={}),
    ]
    rep = GateReport(results=results, timestamp=datetime.now(timezone.utc), strategy_id="test")
    assert rep.passed is True


def test_gate_report_one_failed_false():
    results = [
        GateResult(name="a", passed=True, detail="ok", metric={}),
        GateResult(name="b", passed=False, detail="bad", metric={}, remediation="fix it"),
    ]
    rep = GateReport(results=results, timestamp=datetime.now(timezone.utc), strategy_id="test")
    assert rep.passed is False


def test_gate_report_to_markdown_includes_table():
    results = [
        GateResult(name="costs", passed=False, detail="ratio 2.1", metric={"ratio": 2.1}, remediation="raise threshold"),
    ]
    rep = GateReport(results=results, timestamp=datetime(2026, 5, 13, tzinfo=timezone.utc), strategy_id="abc")
    md = rep.to_markdown()
    assert "Gate Report" in md
    assert "costs" in md
    assert "FAIL" in md
    assert "raise threshold" in md
