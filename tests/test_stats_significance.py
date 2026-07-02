import numpy as np

from harness_core.engine.stats.significance import (
    SharpeCI, TStatResult, PermutationResult,
    sharpe_with_ci, t_stat_mean, permutation_test,
)


def test_sharpe_with_ci_known_distribution():
    rng = np.random.default_rng(42)
    returns = rng.normal(0.001, 0.01, 1000)
    result = sharpe_with_ci(returns, alpha=0.05, block_size=20)
    assert isinstance(result, SharpeCI)
    assert result.ci_lower < result.sharpe < result.ci_upper
    assert (result.ci_upper - result.ci_lower) < 1.0


def test_sharpe_with_ci_zero_mean():
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 0.01, 500)
    result = sharpe_with_ci(returns, alpha=0.05, block_size=10)
    assert result.ci_lower < 0 < result.ci_upper, "CI for zero-mean must straddle zero"


def test_t_stat_zero_mean():
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 0.01, 200)
    result = t_stat_mean(returns, autocorr_correct=True)
    assert isinstance(result, TStatResult)
    assert abs(result.t_stat) < 2.0
    assert result.p_value > 0.05


def test_t_stat_positive_mean():
    rng = np.random.default_rng(42)
    returns = rng.normal(0.005, 0.01, 500)
    result = t_stat_mean(returns, autocorr_correct=True)
    assert result.t_stat > 4.0
    assert result.p_value < 0.001


def test_permutation_test_random_entries_no_significance():
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 0.01, 200)
    result = permutation_test(returns, n_permutations=500, random_seed=0)
    assert isinstance(result, PermutationResult)
    assert 0.05 < result.percentile < 0.95


def test_permutation_test_strong_signal_high_percentile():
    rng = np.random.default_rng(42)
    returns = rng.normal(0.01, 0.005, 200)
    result = permutation_test(returns, n_permutations=500, random_seed=0)
    assert result.percentile > 0.95
