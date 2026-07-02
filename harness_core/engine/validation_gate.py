from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from harness_core.compiler.compiler import CompiledStrategy
from harness_core.engine.backtest import run_backtest

CRISIS_PERIODS: dict[str, tuple[str, str]] = {
    "covid_crash": ("2020-03-09", "2020-03-23"),
    "china_ban": ("2021-05-12", "2021-05-23"),
    "luna_ust": ("2022-05-05", "2022-05-12"),
    "ftx_collapse": ("2022-11-06", "2022-11-14"),
    "bear_bottom": ("2022-06-01", "2022-06-18"),
    "aug_2024_unwind": ("2024-08-02", "2024-08-05"),
}


@dataclass
class WalkForwardSegment:
    segment: int
    is_sharpe: float
    oos_sharpe: float
    oos_return_pct: float
    oos_max_dd: float
    is_trades: int
    oos_trades: int


@dataclass
class WalkForwardResult:
    n_segments: int
    segments: list[WalkForwardSegment]
    wfe: float
    verdict: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_segments": self.n_segments,
            "wfe": self.wfe,
            "verdict": self.verdict,
            "message": self.message,
            "segments": [s.__dict__ for s in self.segments],
        }


@dataclass
class CrisisStressResult:
    periods: dict[str, dict[str, Any]] = field(default_factory=dict)
    worst_dd_pct: float = 0.0
    worst_period: str = ""
    pass_: bool = True
    threshold_dd_pct: float = 30.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "periods": self.periods,
            "worst_dd_pct": self.worst_dd_pct,
            "worst_period": self.worst_period,
            "threshold_dd_pct": self.threshold_dd_pct,
            "pass": self.pass_,
        }


def _parse(d: str) -> datetime:
    return datetime.fromisoformat(d).replace(tzinfo=timezone.utc)


def _split_into_segments(start: datetime, end: datetime, n: int) -> list[tuple[datetime, datetime]]:
    total = (end - start).total_seconds()
    if total <= 0 or n < 2:
        return [(start, end)]
    step = total / n
    return [
        (start + timedelta(seconds=i * step), start + timedelta(seconds=(i + 1) * step))
        for i in range(n)
    ]


def walk_forward_analysis(
    compiled: CompiledStrategy,
    start_date: str,
    end_date: str,
    initial_capital: float = 10_000.0,
    n_segments: int = 5,
) -> WalkForwardResult:
    """Anchored walk-forward: in-sample = all prior segments, out-of-sample = current segment.

    Computes Sharpe ratios per segment and reports Walk-Forward Efficiency
    (mean OOS Sharpe / mean IS Sharpe). WFE >= 0.5 = generalises.
    """
    start = _parse(start_date)
    end = _parse(end_date)
    segments = _split_into_segments(start, end, n_segments)

    results: list[WalkForwardSegment] = []
    for i in range(1, len(segments)):
        is_start, _ = segments[0]
        _, is_end = segments[i - 1]
        oos_start, oos_end = segments[i]

        is_res = run_backtest(
            compiled,
            start_date=is_start.isoformat(),
            end_date=is_end.isoformat(),
            initial_capital=initial_capital,
        )
        oos_res = run_backtest(
            compiled,
            start_date=oos_start.isoformat(),
            end_date=oos_end.isoformat(),
            initial_capital=initial_capital,
        )

        results.append(
            WalkForwardSegment(
                segment=i,
                is_sharpe=is_res.metrics.get("sharpe_ratio", 0.0) or 0.0,
                oos_sharpe=oos_res.metrics.get("sharpe_ratio", 0.0) or 0.0,
                oos_return_pct=oos_res.metrics.get("total_return_pct", 0.0) or 0.0,
                oos_max_dd=oos_res.metrics.get("max_drawdown_pct", 0.0) or 0.0,
                is_trades=is_res.metrics.get("trade_count", 0) or 0,
                oos_trades=oos_res.metrics.get("trade_count", 0) or 0,
            )
        )

    if not results:
        return WalkForwardResult(0, [], 0.0, "ERROR", "Not enough segments")

    is_mean = sum(r.is_sharpe for r in results) / len(results)
    oos_mean = sum(r.oos_sharpe for r in results) / len(results)
    if is_mean <= 0:
        wfe = 0.0
    else:
        wfe = oos_mean / is_mean

    if wfe >= 0.5:
        verdict, message = "PASS", f"WFE={wfe:.2f} ≥ 0.5 — strategy generalises"
    elif wfe >= 0.3:
        verdict, message = "WARNING", f"WFE={wfe:.2f} marginal — proceed with caution"
    else:
        verdict, message = "FAIL", f"WFE={wfe:.2f} < 0.3 — overfit"

    return WalkForwardResult(
        n_segments=len(results),
        segments=results,
        wfe=round(wfe, 3),
        verdict=verdict,
        message=message,
    )


def crisis_stress(
    compiled: CompiledStrategy,
    initial_capital: float = 10_000.0,
    threshold_dd_pct: float = 30.0,
) -> CrisisStressResult:
    res = CrisisStressResult(threshold_dd_pct=threshold_dd_pct)
    worst = 0.0
    worst_name = ""
    for name, (s, e) in CRISIS_PERIODS.items():
        run = run_backtest(
            compiled,
            start_date=s,
            end_date=e,
            initial_capital=initial_capital,
        )
        if run.status != "ok":
            res.periods[name] = {"status": "skipped", "reason": run.error}
            continue
        dd = run.metrics.get("max_drawdown_pct", 0.0) or 0.0
        ret = run.metrics.get("total_return_pct", 0.0) or 0.0
        res.periods[name] = {
            "status": "ok",
            "max_drawdown_pct": dd,
            "total_return_pct": ret,
            "trade_count": run.metrics.get("trade_count", 0) or 0,
        }
        if dd > worst:
            worst = dd
            worst_name = name
    res.worst_dd_pct = worst
    res.worst_period = worst_name
    res.pass_ = worst < threshold_dd_pct
    return res


def sharpe_ci_lower(sharpe: float, n_trades: int, confidence: float = 0.95) -> float:
    if n_trades <= 0:
        return -math.inf
    se = math.sqrt((1 + 0.5 * sharpe ** 2) / n_trades)
    z = 1.96 if confidence >= 0.95 else 1.645
    return sharpe - z * se
