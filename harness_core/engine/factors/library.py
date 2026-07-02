"""Factor library — V1 stubs returning zero-series; real impls fetch historical data."""
from __future__ import annotations
from typing import Callable
import pandas as pd


FACTORS: dict[str, Callable[[pd.DatetimeIndex], pd.Series]] = {
    "btc_return": lambda dates: pd.Series(0.0, index=dates),
    "momentum_12_1": lambda dates: pd.Series(0.0, index=dates),
    "carry": lambda dates: pd.Series(0.0, index=dates),
    "vol_of_vol": lambda dates: pd.Series(0.0, index=dates),
    "btc_basis": lambda dates: pd.Series(0.0, index=dates),
}


def factor_returns(dates: pd.DatetimeIndex, factor_names: list[str] | None = None) -> pd.DataFrame:
    """Build a DataFrame of factor returns aligned to the given dates."""
    names = factor_names or list(FACTORS.keys())
    return pd.DataFrame({name: FACTORS[name](dates) for name in names})
