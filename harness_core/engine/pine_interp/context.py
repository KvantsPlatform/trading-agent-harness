from dataclasses import dataclass, field
from harness_core.engine.pine_interp.history import SeriesHistory


@dataclass
class InterpContext:
    bar_state: dict = field(default_factory=dict)
    persistent_state: dict = field(default_factory=dict)
    initialized_vars: set = field(default_factory=set)
    history: dict[str, SeriesHistory] = field(default_factory=dict)
    bar_index: int = 0

    def advance_bar(self) -> None:
        self.bar_state.clear()
        self.bar_index += 1

    def lookup(self, name):
        if name in self.bar_state:
            return self.bar_state[name]
        if name in self.persistent_state:
            return self.persistent_state[name]
        raise NameError(f"undefined: {name}")

    def assign(self, name, value) -> None:
        self.bar_state[name] = value

    def set_var(self, name, value) -> None:
        """`var x = expr` semantics: only initialize once."""
        if name in self.initialized_vars:
            return
        self.persistent_state[name] = value
        self.initialized_vars.add(name)

    def is_var_initialized(self, name) -> bool:
        return name in self.initialized_vars

    def push_history(self, name: str, value, max_depth: int = 5000) -> None:
        if name not in self.history:
            self.history[name] = SeriesHistory(max_depth=max_depth)
        self.history[name].push(value)

    def history_at(self, name: str, lookback: int):
        if name not in self.history:
            from harness_core.engine.pine_interp.values import NA
            return NA
        return self.history[name].get(lookback)
