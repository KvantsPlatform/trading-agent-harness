"""Per-bar wall-clock budget for the Pine interpreter.

The interpreter runs from multiple call sites:
  * tests + CLI tools — main thread of the main interpreter
  * FastAPI request handlers — uvicorn worker threads
  * Optuna sweep trials — ThreadPoolExecutor workers

`signal.setitimer` only works on the main thread of the main interpreter,
which made the signal-based timer silently no-op in workers and left a
runaway `while` loop bounded only by the 10k iteration cap.

Instead we record a deadline in a `threading.local()` slot on entry, and
the lowering layer calls `check_deadline()` at loop iteration boundaries
and per-statement inside blocks. This works in any thread.

Trade-off vs. the signal approach:
  * Pro: thread-safe, no platform-specific calls, predictable enforcement.
  * Con: doesn't preempt a single arbitrarily expensive expression — only
    crosses checkpoints. That's acceptable because the expensive shapes in
    Pine are loops and multi-statement blocks, which are exactly where we
    check.
"""

import threading
from contextlib import contextmanager
from time import monotonic

from harness_core.engine.pine_interp.errors import InterpreterTimeout

_state = threading.local()


@contextmanager
def with_time_budget(milliseconds: int = 50):
    """Arm a deadline for the current thread; `check_deadline()` enforces it.

    Nestable: an inner `with_time_budget` shadows the outer deadline and
    restores it on exit. Each thread maintains its own deadline state via
    `threading.local()`.
    """
    previous = getattr(_state, "deadline", None)
    previous_budget = getattr(_state, "budget_ms", None)
    _state.deadline = monotonic() + milliseconds / 1000.0
    _state.budget_ms = milliseconds
    try:
        yield
    finally:
        _state.deadline = previous
        _state.budget_ms = previous_budget


def check_deadline() -> None:
    """Raise `InterpreterTimeout` if the active deadline has passed.

    Safe to call when no budget is active — becomes a no-op.
    Called at strategic checkpoints by the lowering layer (loop bodies,
    block statements).
    """
    deadline = getattr(_state, "deadline", None)
    if deadline is not None and monotonic() > deadline:
        budget = getattr(_state, "budget_ms", None)
        raise InterpreterTimeout(
            f"interpreter exceeded its per-bar budget ({budget}ms)"
            if budget is not None
            else "interpreter exceeded its per-bar budget"
        )
