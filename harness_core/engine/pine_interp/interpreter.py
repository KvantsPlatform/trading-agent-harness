# backend/app/engine/pine_interp/interpreter.py
"""Public Pine interpreter wrapping per-bar evaluation of a pine-custom node.

A `CustomNodeInterpreter` is constructed once with a snippet (Pine source) and
an input/output signature. Its `eval(bar_data, upstream_history)` is invoked
per bar from the backtest loop; it returns the named output value (or NA on
any internal failure).
"""
from collections import defaultdict

from harness_core.pine_parser.lexer import tokenize
from harness_core.pine_parser.parser import Parser
from harness_core.engine.pine_interp.lowering import lower_program
from harness_core.engine.pine_interp.context import InterpContext
from harness_core.engine.pine_interp.sandbox import with_time_budget
from harness_core.engine.pine_interp.values import NA


class CustomNodeInterpreter:
    def __init__(self, node_id: str, snippet: str, inputs: list, outputs: list,
                 time_budget_ms: int = 50):
        self.node_id = node_id
        self.snippet = snippet
        self.inputs = inputs
        self.outputs = outputs
        self.time_budget_ms = time_budget_ms
        self.ctx = InterpContext()
        prog = Parser(tokenize(snippet)).parse_program()
        self._run = lower_program(prog)
        self.failure_count: dict[str, int] = defaultdict(int)

    def eval(self, bar_data: dict, upstream_history: dict | None = None):
        self._add_derived_price_series(bar_data)
        # Push current bar values into the context's history so ta.* and
        # series indexing (e.g. close[1]) can look back across bars.
        for name, value in bar_data.items():
            self.ctx.push_history(name, value)
        try:
            with with_time_budget(self.time_budget_ms):
                self._run(self.ctx, bar_data)
        except Exception as e:  # ZeroDivisionError, NameError, IterationLimitExceeded, InterpreterTimeout, etc.
            self.failure_count[type(e).__name__] += 1
            self.ctx.advance_bar()
            return NA
        # Read the output binding (single-output for v1)
        out_name = self.outputs[0]["name"]
        value = self.ctx.persistent_state.get(out_name, self.ctx.bar_state.get(out_name, NA))
        self.ctx.advance_bar()
        return value

    def _add_derived_price_series(self, bar_data: dict) -> None:
        try:
            high = float(bar_data["high"])
            low = float(bar_data["low"])
            close = float(bar_data["close"])
        except (KeyError, TypeError, ValueError):
            return
        open_ = float(bar_data.get("open", close))
        bar_data.setdefault("hl2", (high + low) / 2.0)
        bar_data.setdefault("hlc3", (high + low + close) / 3.0)
        bar_data.setdefault("ohlc4", (open_ + high + low + close) / 4.0)
        prev_close = self.ctx.history_at("close", 0)
        if prev_close is NA:
            prev_close = close
        tr = max(high - low, abs(high - float(prev_close)), abs(low - float(prev_close)))
        bar_data.setdefault("ta.tr", tr)
        bar_data.setdefault("tr", tr)
