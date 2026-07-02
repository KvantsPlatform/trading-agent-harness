"""Statistics mining toolbox: each function tested against synthetic data."""
import numpy as np
import pandas as pd


def test_autocorrelation_detects_known_ar1():
    """AR(1) series with phi=0.7 → acf[1] ≈ 0.7."""
    from harness_core.engine.mining.autocorrelation import compute_autocorrelation
    rng = np.random.default_rng(42)
    n = 1000
    eps = rng.normal(0, 1, n)
    x = np.zeros(n)
    for i in range(1, n):
        x[i] = 0.7 * x[i-1] + eps[i]
    result = compute_autocorrelation(pd.Series(x), lags=[1, 5, 10])
    assert abs(result["1"]["acf"] - 0.7) < 0.05
    assert result["1"]["p_value"] < 0.001


def test_autocorrelation_iid_near_zero():
    from harness_core.engine.mining.autocorrelation import compute_autocorrelation
    rng = np.random.default_rng(42)
    result = compute_autocorrelation(pd.Series(rng.normal(0, 1, 500)), lags=[1, 2, 3])
    assert abs(result["1"]["acf"]) < 0.15


def test_conditional_moment_detects_shift():
    from harness_core.engine.mining.conditional_moment import compute_conditional_moment
    rng = np.random.default_rng(42)
    cond = rng.random(1000) > 0.5
    returns = np.where(cond, rng.normal(0.02, 0.01, 1000), rng.normal(0.0, 0.01, 1000))
    df = pd.DataFrame({"cond": cond, "returns": returns})
    result = compute_conditional_moment(df, condition_col="cond", target_col="returns")
    assert result["conditional_mean"] > result["unconditional_mean"]
    assert result["t_stat"] > 5
    assert result["p_value"] < 0.001


def test_regime_conditional_filters_correctly():
    from harness_core.engine.mining.regime_conditional import compute_regime_conditional_metric
    df = pd.DataFrame({
        "regime": ["chop"] * 100 + ["bull_trending"] * 100,
        "returns": list(np.random.default_rng(0).normal(0, 0.01, 100))
                 + list(np.random.default_rng(1).normal(0.01, 0.005, 100)),
    })
    result = compute_regime_conditional_metric(df, regime="chop", metric="mean", target_col="returns")
    assert result["n_observations"] == 100
    assert abs(result["value"]) < 0.005


def test_event_response_aggregates_window():
    from harness_core.engine.mining.event_response import compute_event_response
    n = 500
    returns = np.zeros(n)
    event_idx = [50, 150, 250, 350]
    for i in event_idx:
        returns[i] = 0.01
    df = pd.DataFrame({"returns": returns})
    events = pd.Series(event_idx)
    result = compute_event_response(df, target_col="returns", event_indices=events,
                                     window_before=2, window_after=2)
    # Event bar is at index 2 in the window [event-2, event-1, event, event+1, event+2]
    assert result["mean_path"][2] > 0.005
    assert len(result["mean_path"]) == 5


def test_cross_asset_lag_detects_lead():
    from harness_core.engine.mining.cross_asset import compute_cross_asset_lag
    rng = np.random.default_rng(42)
    n = 500
    x = rng.normal(0, 1, n)
    y = np.zeros(n)
    for t in range(3, n):
        y[t] = x[t-3] + 0.1 * rng.normal(0, 1)
    df = pd.DataFrame({"leader": x, "follower": y})
    result = compute_cross_asset_lag(df, leader_col="leader", follower_col="follower",
                                       lags=[1, 2, 3, 4, 5])
    correlations = {int(k): v["correlation"] for k, v in result.items()}
    assert correlations[3] == max(correlations.values())
    assert correlations[3] > 0.7
