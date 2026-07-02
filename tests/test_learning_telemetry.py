from harness_core.engine.learning.telemetry import build_strategy_telemetry, TelemetryReport


def test_telemetry_zero_data():
    """No deployments or fills — returns valid zero-counts report."""
    report = build_strategy_telemetry(
        strategy_id=999, deployments=[], fills=[], equity_points=[],
    )
    assert isinstance(report, TelemetryReport)
    assert report.fills_count == 0
    assert report.deployment_count == 0


def test_telemetry_aggregates_basic_fields():
    fills = [
        {"side": "buy", "notional": 10000.0, "fee_usd": 4.0,
         "fill_price": 50100.0, "expected_price": 50000.0, "is_close": False,
         "regime": "bull_trending", "ts": "2024-01-01T00:00:00Z"},
        {"side": "sell", "notional": 10000.0, "fee_usd": 4.0,
         "fill_price": 50500.0, "expected_price": 50450.0, "is_close": True,
         "pnl": 400.0, "regime": "bull_trending", "ts": "2024-01-02T00:00:00Z"},
    ]
    equity_points = [
        {"equity": 10000.0, "ts": "2024-01-01T00:00:00Z"},
        {"equity": 10400.0, "ts": "2024-01-02T00:00:00Z"},
    ]
    report = build_strategy_telemetry(
        strategy_id=1, deployments=[{"id": 1, "venue": "binance"}],
        fills=fills, equity_points=equity_points,
    )
    assert report.fills_count == 2
    assert report.total_notional_usd == 20000.0
    assert report.total_fees_usd == 8.0
    assert report.realized_fee_bps == 4.0  # 8 / 20000 * 10000
    assert report.latest_equity == 10400.0
    assert report.runtime_return_pct == 4.0
    assert report.realized_pnl_usd == 400.0
    assert len(report.closed_trades) == 1
    assert report.closed_trades[0]["regime"] == "bull_trending"


def test_telemetry_realized_slippage_computed():
    fills = [
        {"side": "buy", "notional": 10000.0, "fee_usd": 4.0,
         "fill_price": 50050.0, "expected_price": 50000.0, "is_close": False, "ts": "2024-01-01T00:00:00Z"},
    ]
    report = build_strategy_telemetry(
        strategy_id=1, deployments=[{"id": 1, "venue": "binance"}],
        fills=fills, equity_points=[],
    )
    # 50 / 50000 * 10000 = 10 bps
    assert 8.0 <= report.realized_slippage_bps <= 12.0


def test_telemetry_ignores_missing_expected_price_for_slippage():
    fills = [
        {"side": "buy", "notional": 10000.0, "fee_usd": 4.0,
         "fill_price": 50050.0, "expected_price": None, "is_close": False, "ts": "2024-01-01T00:00:00Z"},
    ]

    report = build_strategy_telemetry(
        strategy_id=1, deployments=[{"id": 1, "venue": "binance"}],
        fills=fills, equity_points=[],
    )

    assert report.realized_slippage_bps == 0.0


def test_telemetry_combines_deployment_tagged_equity_curves():
    equity_points = [
        {"deployment_id": "a", "equity": 10000.0, "ts": "2026-05-15T10:00:00"},
        {"deployment_id": "b", "equity": 20000.0, "ts": "2026-05-15T10:30:00"},
        {"deployment_id": "a", "equity": 11000.0, "ts": "2026-05-15T11:00:00"},
        {"deployment_id": "b", "equity": 19000.0, "ts": "2026-05-15T12:00:00"},
    ]

    report = build_strategy_telemetry(
        strategy_id=1,
        deployments=[{"deployment_id": "a"}, {"deployment_id": "b"}],
        fills=[],
        equity_points=equity_points,
    )

    assert report.start_equity == 30000.0
    assert report.latest_equity == 30000.0
    assert report.runtime_return_pct == 0.0
