from datetime import datetime, timezone
from unittest.mock import patch
from harness_core.engine.market_state.snapshot import current_market_state, MarketState, market_state_to_markdown


def test_current_market_state_returns_dataclass():
    with patch("harness_core.engine.market_state.snapshot._fetch_spot_price", return_value=50000.0), \
         patch("harness_core.engine.market_state.snapshot._fetch_perp_price", return_value=50050.0), \
         patch("harness_core.engine.market_state.snapshot._fetch_realized_vol_30d", return_value=0.60), \
         patch("harness_core.engine.market_state.snapshot._fetch_vol_percentile_1y", return_value=0.75), \
         patch("harness_core.engine.market_state.snapshot._fetch_regime", return_value="chop"), \
         patch("harness_core.engine.market_state.snapshot._fetch_funding_rate", return_value=(0.0001, 0.00012)), \
         patch("harness_core.engine.market_state.snapshot._fetch_open_interest", return_value=1_500_000_000.0):
        result = current_market_state(venue="binance", asset="BTC-USDT-PERP")
    assert isinstance(result, MarketState)
    assert result.spot_price == 50000.0
    assert result.basis_bps is not None
    assert result.regime == "chop"


def test_market_state_handles_no_perp():
    with patch("harness_core.engine.market_state.snapshot._fetch_spot_price", return_value=50000.0), \
         patch("harness_core.engine.market_state.snapshot._fetch_perp_price", return_value=None), \
         patch("harness_core.engine.market_state.snapshot._fetch_realized_vol_30d", return_value=0.5), \
         patch("harness_core.engine.market_state.snapshot._fetch_vol_percentile_1y", return_value=0.5), \
         patch("harness_core.engine.market_state.snapshot._fetch_regime", return_value="bull_trending"), \
         patch("harness_core.engine.market_state.snapshot._fetch_funding_rate", return_value=(None, None)), \
         patch("harness_core.engine.market_state.snapshot._fetch_open_interest", return_value=None):
        result = current_market_state(venue="coinbase", asset="BTC-USD")
    assert result.perp_price is None
    assert result.basis_bps is None


def test_market_state_to_markdown():
    ms = MarketState(
        venue="binance", asset="BTC-USDT-PERP", timestamp=datetime(2026, 5, 14, tzinfo=timezone.utc),
        spot_price=50000.0, perp_price=50050.0, basis_bps=10.0,
        realized_vol_30d=0.60, realized_vol_percentile_1y=0.75,
        regime="chop", funding_rate_current=0.0001, funding_rate_8h_avg=0.00012,
        open_interest_usd=1_500_000_000.0, next_funding_hours=4.0,
    )
    md = market_state_to_markdown(ms)
    assert "Market State" in md
    assert "binance" in md
    assert "chop" in md
    assert "75" in md
