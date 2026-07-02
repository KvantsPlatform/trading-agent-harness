from collections import deque
from harness_core.engine.pine_interp.values import NA


class SeriesHistory:
    """Ring buffer of the most recent values of a series.

    `get(0)` returns the current bar's value; `get(k)` looks back k bars.
    Beyond the recorded history → NA (matches Pine semantics).
    """

    def __init__(self, max_depth: int = 5000):
        self._buf: deque = deque(maxlen=max_depth)

    def push(self, value) -> None:
        self._buf.append(value)

    def get(self, lookback: int):
        if lookback < 0:
            return NA
        idx = -1 - lookback  # most-recent at end
        if -idx > len(self._buf):
            return NA
        return self._buf[idx]

    def __len__(self) -> int:
        return len(self._buf)
