"""Walk-forward backtest orchestrator.

Slides train/test windows across the data range, runs the backtest engine on each,
aggregates per-window OOS stats into a WalkForwardReport.

Phase 1 ships with reoptimize=False (sliding evaluation only — strategy parameters
are not re-fit per window). Parameter sweeping lives in Phase 3.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from harness_core.engine.walkforward.report import WalkForwardReport, WalkForwardWindow


def _run_window_backtest(
    *,
    graph: dict[str, Any],
    period_start: datetime,
    period_end: datetime,
    cost_model: Callable | None = None,
) -> Any:
    """Indirection so tests can patch this without touching the real engine."""
    from harness_core.engine.backtest import run_backtest  # type: ignore
    return run_backtest(
        graph=graph,
        start=period_start,
        end=period_end,
        cost_model=cost_model,
    )  # type: ignore[call-arg]


def walk_forward(
    *,
    graph: dict[str, Any],
    start: datetime,
    end: datetime,
    train_window_days: int = 90,
    test_window_days: int = 30,
    step_days: int = 30,
    cost_model: Callable | None = None,
    reoptimize: bool = False,
) -> WalkForwardReport:
    """Roll train/test windows across [start, end]."""
    if reoptimize:
        raise NotImplementedError("Phase 1 ships with reoptimize=False; parameter sweeping is Phase 3.")

    windows: list[WalkForwardWindow] = []
    cursor = start
    while True:
        train_start = cursor
        train_end = train_start + timedelta(days=train_window_days)
        test_start = train_end
        test_end = test_start + timedelta(days=test_window_days)
        if test_end > end:
            break

        train_result = _run_window_backtest(graph=graph, period_start=train_start, period_end=train_end, cost_model=cost_model)
        test_result = _run_window_backtest(graph=graph, period_start=test_start, period_end=test_end, cost_model=cost_model)

        def _pluck(result: Any, key: str, default: Any = 0.0) -> Any:
            metrics = getattr(result, "metrics", {}) or {}
            if key in metrics:
                return metrics[key]
            return getattr(result, key, default)

        windows.append(WalkForwardWindow(
            train_start=train_start,
            train_end=train_end,
            test_start=test_start,
            test_end=test_end,
            train_sharpe=float(_pluck(train_result, "sharpe", 0.0)),
            test_sharpe=float(_pluck(test_result, "sharpe", 0.0)),
            train_trades=int(_pluck(train_result, "num_trades", 0)),
            test_trades=int(_pluck(test_result, "num_trades", 0)),
            train_max_dd=float(_pluck(train_result, "max_drawdown_pct", 0.0)),
            test_max_dd=float(_pluck(test_result, "max_drawdown_pct", 0.0)),
            test_returns=list(getattr(test_result, "daily_returns", []) or []),
        ))

        cursor = cursor + timedelta(days=step_days)

    return WalkForwardReport(windows=windows)
