"""Walk-forward report dataclasses with aggregate stats and serialization."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from statistics import mean, stdev
from typing import Any


@dataclass
class WalkForwardWindow:
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime
    train_sharpe: float
    test_sharpe: float
    train_trades: int
    test_trades: int
    train_max_dd: float
    test_max_dd: float
    test_returns: list[float]


@dataclass
class WalkForwardReport:
    windows: list[WalkForwardWindow]

    @property
    def mean_oos_sharpe(self) -> float:
        if not self.windows:
            return 0.0
        return mean(w.test_sharpe for w in self.windows)

    @property
    def oos_sharpe_std(self) -> float:
        if len(self.windows) < 2:
            return 0.0
        return stdev(w.test_sharpe for w in self.windows)

    @property
    def is_oos_gap_sharpe(self) -> float:
        if not self.windows:
            return 0.0
        return mean(w.train_sharpe - w.test_sharpe for w in self.windows)

    @property
    def total_oos_trades(self) -> int:
        return sum(w.test_trades for w in self.windows)

    @property
    def total_oos_returns(self) -> list[float]:
        out: list[float] = []
        for w in self.windows:
            out.extend(w.test_returns)
        return out

    @property
    def stability_score(self) -> float:
        if not self.windows:
            return 0.0
        return sum(1 for w in self.windows if w.test_sharpe > 0) / len(self.windows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "windows": [
                {
                    "train_start": w.train_start.isoformat(),
                    "train_end": w.train_end.isoformat(),
                    "test_start": w.test_start.isoformat(),
                    "test_end": w.test_end.isoformat(),
                    "train_sharpe": w.train_sharpe,
                    "test_sharpe": w.test_sharpe,
                    "train_trades": w.train_trades,
                    "test_trades": w.test_trades,
                    "train_max_dd": w.train_max_dd,
                    "test_max_dd": w.test_max_dd,
                    "test_returns": list(w.test_returns),
                }
                for w in self.windows
            ],
            "mean_oos_sharpe": self.mean_oos_sharpe,
            "oos_sharpe_std": self.oos_sharpe_std,
            "is_oos_gap_sharpe": self.is_oos_gap_sharpe,
            "total_oos_trades": self.total_oos_trades,
            "stability_score": self.stability_score,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WalkForwardReport":
        windows = [
            WalkForwardWindow(
                train_start=datetime.fromisoformat(w["train_start"]),
                train_end=datetime.fromisoformat(w["train_end"]),
                test_start=datetime.fromisoformat(w["test_start"]),
                test_end=datetime.fromisoformat(w["test_end"]),
                train_sharpe=w["train_sharpe"],
                test_sharpe=w["test_sharpe"],
                train_trades=w["train_trades"],
                test_trades=w["test_trades"],
                train_max_dd=w["train_max_dd"],
                test_max_dd=w["test_max_dd"],
                test_returns=w["test_returns"],
            )
            for w in d.get("windows", [])
        ]
        return cls(windows=windows)
