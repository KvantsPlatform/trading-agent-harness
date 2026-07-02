import numpy as np

from harness_core.engine.stats.bootstrap import block_bootstrap, politis_white_block_size


def test_politis_white_returns_positive_int():
    rng = np.random.default_rng(42)
    returns = rng.normal(0.001, 0.02, 250)
    b = politis_white_block_size(returns)
    assert isinstance(b, int)
    assert 1 <= b <= len(returns) // 2


def test_politis_white_larger_for_autocorrelated_series():
    rng = np.random.default_rng(42)
    iid = rng.normal(0, 1, 500)
    ar = np.zeros(500)
    eps = rng.normal(0, 1, 500)
    for i in range(1, 500):
        ar[i] = 0.7 * ar[i - 1] + eps[i]
    b_iid = politis_white_block_size(iid)
    b_ar = politis_white_block_size(ar)
    assert b_ar > b_iid, f"autocorr series should have larger block: iid={b_iid}, ar={b_ar}"


def test_block_bootstrap_returns_correct_shape():
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 1, 100)
    boot = block_bootstrap(returns, n=200, block_size=10, random_seed=0)
    assert boot.shape == (200, 100)


def test_block_bootstrap_preserves_mean_distribution():
    rng = np.random.default_rng(42)
    returns = rng.normal(0.05, 1.0, 1000)
    boot = block_bootstrap(returns, n=500, block_size=20, random_seed=0)
    sample_means = boot.mean(axis=1)
    assert abs(sample_means.mean() - returns.mean()) < 0.05


def test_block_bootstrap_auto_block_size():
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 1, 200)
    boot = block_bootstrap(returns, n=100, block_size="auto", random_seed=0)
    assert boot.shape == (100, 200)
