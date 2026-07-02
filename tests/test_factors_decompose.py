import numpy as np
import pandas as pd
from harness_core.engine.factors.decompose import decompose_returns, FactorDecomposition


def test_pure_alpha_verdict():
    """Returns uncorrelated with factors, no strong mean → noise or pure_alpha verdict."""
    rng = np.random.default_rng(42)
    n = 500
    strategy_ret = rng.normal(0.002, 0.01, n)
    factors_df = pd.DataFrame({
        "btc_return": rng.normal(0, 0.02, n),
        "momentum_12_1": rng.normal(0, 0.02, n),
        "carry": rng.normal(0, 0.01, n),
        "vol_of_vol": rng.normal(0, 0.005, n),
    })
    result = decompose_returns(strategy_ret, factors_df)
    assert isinstance(result, FactorDecomposition)
    assert all(abs(b) < 0.3 for b in result.factor_betas.values())
    assert result.flag in ("pure_alpha", "noise")


def test_factor_levered_verdict():
    """Strategy returns ≈ 0.8 * btc_return → flag factor_levered."""
    rng = np.random.default_rng(42)
    n = 500
    btc = rng.normal(0, 0.02, n)
    strategy_ret = 0.8 * btc + 0.001 * rng.normal(0, 1, n)
    factors_df = pd.DataFrame({
        "btc_return": btc,
        "momentum_12_1": rng.normal(0, 0.02, n),
        "carry": rng.normal(0, 0.01, n),
        "vol_of_vol": rng.normal(0, 0.005, n),
    })
    result = decompose_returns(strategy_ret, factors_df)
    assert abs(result.factor_betas["btc_return"]) > 0.5
    assert result.flag == "factor_levered"


def test_r_squared_in_range():
    rng = np.random.default_rng(0)
    n = 300
    strategy_ret = rng.normal(0.001, 0.01, n)
    factors_df = pd.DataFrame({"btc_return": rng.normal(0, 0.02, n)})
    result = decompose_returns(strategy_ret, factors_df)
    assert 0.0 <= result.r_squared <= 1.0


def test_library_factor_returns_returns_dataframe():
    from harness_core.engine.factors.library import factor_returns
    dates = pd.date_range("2024-01-01", periods=100, freq="1h")
    df = factor_returns(dates)
    assert isinstance(df, pd.DataFrame)
    assert len(df) == 100
    assert "btc_return" in df.columns
