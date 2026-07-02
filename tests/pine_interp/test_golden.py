"""Task 19.3 — Pine interpreter goldens.

Each entry in ``backend/tests/fixtures/golden_interp.json`` pairs a Pine
snippet with a sequence of bar dicts and the expected value at the last bar.
The test wires a ``CustomNodeInterpreter``, walks the bars, and asserts the
last value matches within tolerance.
"""
from __future__ import annotations

import json
from pathlib import Path

# Side-effect imports: register all built-in dispatchers.
import harness_core.engine.pine_interp.builtins.math  # noqa: F401
import harness_core.engine.pine_interp.builtins.pine  # noqa: F401
import harness_core.engine.pine_interp.builtins.ta  # noqa: F401

import pytest

from harness_core.engine.pine_interp.interpreter import CustomNodeInterpreter
from harness_core.engine.pine_interp.values import is_na


GOLDEN_PATH = Path(__file__).parent.parent / "fixtures" / "golden_interp.json"
GOLDENS = json.loads(GOLDEN_PATH.read_text())["entries"]


def _approx_eq(actual, expected, tol: float) -> bool:
    if isinstance(expected, bool):
        return actual is expected or actual == expected
    if expected is None:
        return is_na(actual)
    if is_na(actual):
        return False
    return abs(actual - expected) <= tol


@pytest.mark.parametrize("entry", GOLDENS, ids=lambda e: e["id"])
def test_interpreter_golden(entry: dict) -> None:
    interp = CustomNodeInterpreter(
        node_id=entry["id"],
        snippet=entry["snippet"],
        inputs=entry["inputs"],
        outputs=entry["outputs"],
    )
    last_value = None
    for bar in entry["bars"]:
        last_value = interp.eval(bar)
    tol = float(entry.get("tolerance", 1e-9))
    expected = entry["expected_at_last_bar"]
    assert _approx_eq(last_value, expected, tol), (
        f"{entry['id']}: last value {last_value!r} != expected "
        f"{expected!r} (tol={tol})"
    )
