"""Regression tests for the engine-math bughunt fixes.

Covers five confirmed defects in backtest.py + strategy.py:

  * S1  next-bar-open + slippage overlays silently dropped trading
        commissions by recomputing pnl GROSS from the shifted prices.
  * S2  run_backtest fee_rate_maker/fee_rate_taker kwargs were a no-op —
        never threaded into the instrument.
  * S2  realised-volatility annualization hardcoded a 4h-bar factor,
        mis-scaling vol on every other timeframe.
  * S3  intra-bar drawdown's pre-bar-equity correction term was dead
        code (always zero), anchoring adverse MTM to post-close equity.
  * S3  profit_factor was computed pre-overlay and never refreshed, so it
        disagreed with the post-cost win_rate/avg_win/avg_loss.

backtest.py + strategy.py import nautilus_trader at module top — wrap in
importorskip so the file is collectable on CI without nautilus locally.
"""
from __future__ import annotations

import pytest

pytest.importorskip("nautilus_trader")
pytest.importorskip("pandas")

import pandas as pd

from harness_core.engine.backtest import (
    _add_intrabar_drawdown,
    _apply_next_bar_open_fill,
    _apply_slippage_to_trades,
    _recompute_pnl_metrics,
)
from harness_core.engine.instruments import make_perpetual_instrument


def _ohlcv_df(rows: list[tuple[str, float, float, float, float]]) -> pd.DataFrame:
    index = pd.DatetimeIndex([pd.Timestamp(r[0], tz="UTC") for r in rows])
    return pd.DataFrame(
        {
            "open": [r[1] for r in rows],
            "high": [r[2] for r in rows],
            "low": [r[3] for r in rows],
            "close": [r[4] for r in rows],
            "volume": [1.0] * len(rows),
        },
        index=index,
    )


# ─── S1: overlays must preserve trading commissions ───────────────────


def test_next_bar_open_preserves_commission() -> None:
    """Nautilus reports realized_pnl NET of commission. The next-bar-open
    overlay recomputes pnl from shifted prices — it must re-subtract the
    embedded fee, not silently return the GROSS price-delta."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.0),
        ("2024-01-01T01:00:00", 100.0, 102.0, 99.0, 101.5),
        ("2024-01-01T02:00:00", 101.5, 104.0, 101.0, 103.0),
        ("2024-01-01T03:00:00", 103.0, 105.0, 102.0, 104.0),
    ])
    qty = 100.0  # $10k notional @ ~$100
    # Gross price-delta entry->exit = (103 - 100) * 100 = 300.
    # Round-trip commission @ taker 5.5bps/side on ~$10k ≈ $11, so the
    # NET realized pnl Nautilus booked is 300 - 11 = 289.
    fee = 11.0
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": qty,
            "entry_price": 100.0,
            "exit_price": 103.0,
            "exit_reason": "signal",
            "pnl": 300.0 - fee,  # NET of commission
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    o = out[0]
    # Entry shifts to bar 1 open = 100.0, exit (signal) shifts to bar 3
    # open = 103.0 → gross shifted delta = (103 - 100) * 100 = 300.
    gross_shifted = (o["exit_price"] - o["entry_price"]) * qty
    # The reported pnl MUST be below the gross by exactly the preserved fee.
    assert o["pnl"] == pytest.approx(gross_shifted - fee, abs=1e-6)
    assert o["pnl"] < gross_shifted  # commission was NOT dropped


def test_slippage_overlay_preserves_commission_chained() -> None:
    """The slippage overlay runs AFTER next-bar-open and also recomputes
    from gross prices. It must re-subtract the fee carried in the incoming
    (already fee-net) pnl, otherwise the commission is stripped back out."""
    qty = 100.0
    fee = 11.0
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "long",
            "quantity": qty,
            "entry_price": 100.0,
            "exit_price": 103.0,
            "exit_reason": "signal",
            "pnl": 300.0 - fee,  # fee-net, as produced by upstream overlay
        }
    ]
    out = _apply_slippage_to_trades(trades, slippage_bps_per_side=10.0)
    o = out[0]
    gross_slipped = (o["exit_price"] - o["entry_price"]) * qty
    # Reported pnl is gross-slipped minus the preserved commission.
    assert o["pnl"] == pytest.approx(gross_slipped - fee, abs=1e-3)


def test_short_overlay_preserves_commission() -> None:
    """Fee preservation must mirror direction for shorts."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 101.0, 99.5, 100.0),
        ("2024-01-01T01:00:00", 100.0, 100.5, 98.0, 98.5),
        ("2024-01-01T02:00:00", 98.5, 99.0, 96.0, 97.0),
        ("2024-01-01T03:00:00", 97.0, 98.0, 95.0, 96.0),
    ])
    qty = 100.0
    fee = 11.0
    # short: gross = (entry - exit) * qty = (100 - 97) * 100 = 300; net = 289.
    trades = [
        {
            "entry_time": "2024-01-01T00:00:00+00:00",
            "exit_time": "2024-01-01T02:00:00+00:00",
            "direction": "short",
            "quantity": qty,
            "entry_price": 100.0,
            "exit_price": 97.0,
            "exit_reason": "signal",
            "pnl": 300.0 - fee,
        }
    ]
    out = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    o = out[0]
    gross_shifted = (o["entry_price"] - o["exit_price"]) * qty
    assert o["pnl"] == pytest.approx(gross_shifted - fee, abs=1e-6)
    assert o["pnl"] < gross_shifted


# ─── S2: fee_rate kwargs must reach the instrument ────────────────────


def test_make_perpetual_instrument_threads_fee_overrides() -> None:
    """fee_rate_maker/fee_rate_taker were a no-op — overrides must land on
    the CryptoPerpetual so per-venue fee modeling works."""
    inst = make_perpetual_instrument(
        "BTC/USDT:USDT", "binance", reference_price=45000.0,
        maker_fee=0.001, taker_fee=0.005,
    )
    assert float(inst.maker_fee) == pytest.approx(0.001)
    assert float(inst.taker_fee) == pytest.approx(0.005)


def test_make_perpetual_instrument_default_fees_unchanged() -> None:
    """Defaults must reproduce the historical hardcoded literals so the
    one other production caller and the precision test stay stable."""
    inst = make_perpetual_instrument("BTC/USDT:USDT", "binance", reference_price=45000.0)
    assert float(inst.maker_fee) == pytest.approx(0.0002)
    assert float(inst.taker_fee) == pytest.approx(0.00055)


# ─── S2: realised-vol annualization derived from timeframe ────────────


class _StubBar:
    __slots__ = ("close",)

    def __init__(self, close: float) -> None:
        self.close = close


def _vol_strategy(timeframe: str | None, closes: list[float]):
    """Build a minimal strategy stub exercising the manual-indicator path
    without spinning up a Nautilus engine."""
    from collections import deque

    from harness_core.engine.strategy import CompiledKvantsStrategy

    strat = CompiledKvantsStrategy.__new__(CompiledKvantsStrategy)
    pf_params = {} if timeframe is None else {"timeframe": timeframe}
    strat._ir_dict = {"price_feeds": [{"params": pf_params}]}
    strat._vars = {}
    strat._diag_manual_indicator_skips = {}
    strat._bar_history = deque([_StubBar(c) for c in closes])
    return strat


def test_realised_vol_annualization_scales_with_timeframe() -> None:
    """For identical price paths, 1h annualized vol must be sqrt(8760/2190)=2x
    the 4h value, and 1d must be sqrt(365/2190)=0.408x — proving the factor is
    derived from the feed timeframe, not the old hardcoded 4h constant."""
    from harness_core.compiler.compiler import var_name

    closes = [100.0, 101.0, 100.5, 102.0, 101.0, 103.0, 102.0, 104.0]
    node = {"id": "n1", "type": "realised-volatility", "params": {"window": 6, "annualise": True}}

    def vol_for(tf: str) -> float:
        s = _vol_strategy(tf, closes)
        s._compute_manual_indicator(node)
        return s._vars[var_name("n1", "vol")]

    v4h = vol_for("4h")
    v1h = vol_for("1h")
    v1d = vol_for("1d")

    assert v4h > 0
    # 1h has 4x as many bars/year as 4h → annualized sd is 2x.
    assert v1h / v4h == pytest.approx((8760 / 2190) ** 0.5, rel=1e-6)
    # 1d has 365 bars/year vs 2190 for 4h.
    assert v1d / v4h == pytest.approx((365 / 2190) ** 0.5, rel=1e-6)


def test_realised_vol_4h_default_unchanged() -> None:
    """Backward-compat: 4h (and unknown/missing tf, which defaults to 240
    minutes) must reproduce the legacy 365*24/4 = 2190 factor exactly."""
    from harness_core.compiler.compiler import var_name

    closes = [100.0, 101.0, 100.5, 102.0, 101.0, 103.0, 102.0, 104.0]
    node = {"id": "n1", "type": "realised-volatility", "params": {"window": 6, "annualise": True}}

    # Compute the raw per-bar sd to derive the expected annualized value.
    window = closes[-7:]
    returns = [window[i + 1] / window[i] - 1 for i in range(len(window) - 1)]
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / len(returns)
    sd = var ** 0.5
    expected = sd * (365 * 24 / 4) ** 0.5

    s4h = _vol_strategy("4h", closes)
    s4h._compute_manual_indicator(node)
    assert s4h._vars[var_name("n1", "vol")] == pytest.approx(expected, rel=1e-9)

    # Unknown timeframe defaults to 240 min → same as 4h.
    s_unknown = _vol_strategy("99x", closes)
    s_unknown._compute_manual_indicator(node)
    assert s_unknown._vars[var_name("n1", "vol")] == pytest.approx(expected, rel=1e-9)


# ─── S3: intra-bar DD anchors adverse MTM to PRE-bar equity ───────────


def test_intrabar_dd_uses_pre_bar_equity_not_post_close() -> None:
    """A trade closes +profit on a bar but dipped hard intra-bar. The
    intra-bar low must be measured off the PRE-bar equity, not the post-close
    equity that already booked the realized gain (which would understate DD)."""
    df = _ohlcv_df([
        ("2024-01-01T00:00:00", 100.0, 100.0, 100.0, 100.0),
        # Bar 1: position open, dips to 80 intra-bar, closes up at 110.
        ("2024-01-01T01:00:00", 100.0, 110.0, 80.0, 110.0),
        ("2024-01-01T02:00:00", 110.0, 111.0, 109.0, 110.0),
    ])
    initial_capital = 10_000.0
    qty = 100.0  # entry 100 → at low 80, MTM = (80-100)*100 = -2000
    # Equity curve: pre-bar (bar 0) equity 10000; bar 1 closes with the
    # realized +1000 booked → 11000.
    equity_curve = [
        {"timestamp": "2024-01-01T00:00:00+00:00", "equity": 10_000.0},
        {"timestamp": "2024-01-01T01:00:00+00:00", "equity": 11_000.0},
        {"timestamp": "2024-01-01T02:00:00+00:00", "equity": 11_000.0},
    ]
    trades = [
        {
            "entry_time": "2024-01-01T01:00:00+00:00",
            "exit_time": "2024-01-01T01:00:00+00:00",
            "direction": "long",
            "quantity": qty,
            "entry_price": 100.0,
        }
    ]
    augmented, max_dd = _add_intrabar_drawdown(
        equity_curve, trades, df, initial_capital,
    )
    bar1 = next(p for p in augmented if p["timestamp"].startswith("2024-01-01T01:00:00"))
    # Correct: pre-bar equity (10000) + adverse MTM (-2000) = 8000.
    # Buggy (post-close base): 11000 - 2000 = 9000 — understates the dip.
    assert bar1["equity_intrabar_low"] == pytest.approx(8000.0, abs=1e-6)
    # Peak intrabar = 11000, trough = 8000 → DD ≈ 27.27%.
    assert max_dd == pytest.approx((11_000 - 8_000) / 11_000 * 100, abs=0.01)


# ─── S3: profit_factor refreshed from overlaid pnls ───────────────────


def test_profit_factor_recomputed_after_overlays() -> None:
    """profit_factor must be recomputed from the post-overlay pnls so it
    agrees with the refreshed win_rate/avg_win/avg_loss."""
    # Stale pre-overlay metric (what _compute_metrics produced) — deliberately
    # wrong relative to the trades below.
    metrics = {"profit_factor": 99.9, "sharpe_ratio": 1.0}
    trades = [
        {"pnl": 100.0, "entry_price": 100.0, "quantity": 1.0},
        {"pnl": 50.0, "entry_price": 100.0, "quantity": 1.0},
        {"pnl": -30.0, "entry_price": 100.0, "quantity": 1.0},
        {"pnl": -60.0, "entry_price": 100.0, "quantity": 1.0},
    ]
    out = _recompute_pnl_metrics(metrics, trades, initial_capital=10_000.0)
    # gross_win = 150, gross_loss = 90 → PF = 1.667.
    assert out["profit_factor"] == pytest.approx(round(150 / 90, 3))
    # Consistency: PF == (avg_win*wins)/(avg_loss*losses).
    derived = (out["avg_win"] * 2) / (out["avg_loss"] * 2)
    assert out["profit_factor"] == pytest.approx(round(derived, 3), abs=0.01)


def test_profit_factor_none_when_no_losses() -> None:
    """No-loss case keeps the historical None (UI renders as infinity)."""
    metrics = {"profit_factor": 1.0}
    trades = [
        {"pnl": 100.0, "entry_price": 100.0, "quantity": 1.0},
        {"pnl": 50.0, "entry_price": 100.0, "quantity": 1.0},
    ]
    out = _recompute_pnl_metrics(metrics, trades, initial_capital=10_000.0)
    assert out["profit_factor"] is None
