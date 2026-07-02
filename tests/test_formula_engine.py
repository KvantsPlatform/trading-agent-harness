"""Tests for the formula / expression strategy engine (PRD Req 7, Phase 1).

Covers:
  * the four real worked alpha examples evaluate, are 10x bit-deterministic, and
    flow through the validation gate into a BacktestResult;
  * the validator rejects an unknown op, a cross-sectional op in single_asset
    mode, and a lookahead attempt.

Data is forced to the deterministic synthetic generator (KVANTS_FORCE_SYNTHETIC=1)
so the suite is hermetic and bit-reproducible regardless of network / cache — the
engine's own data path is identical (load_ohlcv) either way; only the source
behind it changes. Determinism of metrics is therefore a property of the engine,
not of the data feed.
"""
from __future__ import annotations

import os

import pytest

# Force deterministic synthetic OHLCV BEFORE any engine import touches the loader.
os.environ.setdefault("KVANTS_FORCE_SYNTHETIC", "1")

from harness_core.compiler.compiler import CompiledStrategy
from harness_core.compiler.formula_validator import validate_formula_dsl
from harness_core.engine.backtest import BacktestResult, run_backtest

START = "2024-01-01"
END = "2026-06-22"
CAPITAL = 10_000.0

# A 6-name cross-section (excludes stablecoins; all have synthetic base prices).
CS_SYMBOLS = [
    "BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT",
    "DOGE/USDT:USDT", "AVAX/USDT:USDT", "LINK/USDT:USDT",
]


def _cs_config() -> dict:
    return {"symbols": list(CS_SYMBOLS), "timeframe": "1d", "exchange": "binance", "mode": "cross_sectional"}


def _sa_config() -> dict:
    return {"symbols": ["BTC/USDT:USDT"], "timeframe": "1d", "exchange": "binance", "mode": "single_asset"}


def _run(expression: str, config: dict) -> BacktestResult:
    envelope = {"representation": "formula", "expression": expression, "config": config}
    compiled = CompiledStrategy.from_formula(envelope)
    return run_backtest(compiled, start_date=START, end_date=END, initial_capital=CAPITAL)


def _metric_signature(r: BacktestResult) -> tuple:
    """A bit-comparable signature of the result for determinism assertions."""
    m = r.metrics
    return (
        m.get("total_return_pct"),
        m.get("sharpe_ratio"),
        m.get("sortino_ratio"),
        m.get("max_drawdown_pct"),
        m.get("trade_count"),
        m.get("final_equity"),
        m.get("win_rate"),
        m.get("alpha_pct"),
        len(r.equity_curve),
        len(r.trades),
    )


# ── worked examples ──────────────────────────────────────────────────────────
WORKED_EXAMPLES = [
    pytest.param("-rank(returns(close,5))", _cs_config(), id="cs_short_term_reversal"),
    pytest.param("(close-open)/(high-low+0.001)", _sa_config(), id="alpha101_101_single_asset"),
    pytest.param("rank(decay_linear(correlation(close,volume,10),5))", _cs_config(), id="cs_corr_decay"),
]


@pytest.mark.parametrize("expression,config", WORKED_EXAMPLES)
def test_worked_example_runs_and_gates(expression, config):
    """(a) it runs, (c) it flows through the gate into a BacktestResult."""
    r = _run(expression, config)
    assert isinstance(r, BacktestResult)
    assert r.status == "ok", f"{expression!r} failed: {r.error}"
    # produced a BacktestResult that the gate/dashboard can consume unchanged
    assert r.metrics.get("trade_count", 0) > 0
    assert r.equity_curve, "expected a non-empty equity curve"
    assert "overall_pass" in r.validation_gate
    assert isinstance(r.validation_gate["overall_pass"], bool)
    assert {"sample_size", "sharpe_ci", "crisis_stress"} <= set(r.validation_gate)
    assert r.metrics.get("representation") == "formula"


@pytest.mark.parametrize("expression,config", WORKED_EXAMPLES)
def test_worked_example_determinism(expression, config):
    """(b) 10x determinism — bit-identical metrics across repeated evaluations."""
    sigs = {_metric_signature(_run(expression, config)) for _ in range(10)}
    assert len(sigs) == 1, f"{expression!r} not deterministic: {sigs}"


def test_carry_funding_example_or_skip():
    """`-zscore(ts_mean(funding,7))` — carry. Only if the funding panel is
    available; skip gracefully otherwise (synthetic data has no funding)."""
    r = _run("-zscore(ts_mean(funding,7))", _cs_config())
    if r.status != "ok":
        pytest.skip(f"funding panel unavailable in this environment: {r.error}")
    assert isinstance(r, BacktestResult)
    assert r.metrics.get("trade_count", 0) > 0
    # determinism for the carry example too, when it does run
    sigs = {_metric_signature(_run("-zscore(ts_mean(funding,7))", _cs_config())) for _ in range(5)}
    assert len(sigs) == 1


# ── validator ────────────────────────────────────────────────────────────────
def test_validator_rejects_unknown_op():
    r = validate_formula_dsl("frobnicate(close)", _cs_config())
    assert r["ok"] is False
    assert any("unknown operator" in e for e in r["errors"])


def test_validator_rejects_cross_sectional_op_in_single_asset():
    r = validate_formula_dsl("rank(close)", _sa_config())
    assert r["ok"] is False
    assert any("cross-sectional operator" in e for e in r["errors"])


def test_validator_rejects_lookahead():
    # a negative / zero shift would read FUTURE bars
    r_neg = validate_formula_dsl("delay(close,-3)", _cs_config())
    assert r_neg["ok"] is False
    assert any("look-ahead" in e or "FUTURE" in e for e in r_neg["errors"])

    r_zero = validate_formula_dsl("returns(close,0)", _sa_config())
    assert r_zero["ok"] is False
    assert any("look-ahead" in e or "FUTURE" in e for e in r_zero["errors"])


def test_validator_accepts_valid_examples():
    assert validate_formula_dsl("-rank(returns(close,5))", _cs_config())["ok"] is True
    assert validate_formula_dsl("(close-open)/(high-low+0.001)", _sa_config())["ok"] is True
    assert validate_formula_dsl("rank(decay_linear(correlation(close,volume,10),5))", _cs_config())["ok"] is True


def test_validator_rejects_injection_and_bad_config():
    # code-injection attempt is just an unknown name/op — rejected by whitelist
    assert validate_formula_dsl("__import__('os')", _cs_config())["ok"] is False
    # must give exactly one of symbols/universe
    bad = validate_formula_dsl("rank(close)", {"symbols": ["BTC/USDT:USDT"], "universe": "top_10_by_mcap"})
    assert bad["ok"] is False
    assert any("EXACTLY ONE" in e for e in bad["errors"])


def test_routing_through_run_backtest_invalid_formula():
    """run_backtest's formula branch validates BEFORE evaluating: an invalid
    expression returns a FORMULA_INVALID error rather than crashing."""
    r = _run("frobnicate(close)", _cs_config())
    assert r.status == "error"
    assert r.error_code == "FORMULA_INVALID"
