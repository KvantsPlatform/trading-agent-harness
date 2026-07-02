from typing import Callable

_REGISTRY: dict[str, Callable] = {}

_BLOCKED = {
    "__import__", "exec", "eval", "open", "compile", "globals", "locals",
    "vars", "input", "help",
}
_BLOCKED_PREFIXES = ("os.", "subprocess.", "socket.", "urllib.", "shutil.", "io.")


def register(name: str, fn: Callable) -> None:
    if name in _BLOCKED or any(name.startswith(p) for p in _BLOCKED_PREFIXES):
        raise ValueError(f"dangerous name in dispatch table: {name}")
    _REGISTRY[name] = fn


def lookup(name: str):
    return _REGISTRY.get(name)


def clear_registry_for_test() -> None:
    _REGISTRY.clear()
