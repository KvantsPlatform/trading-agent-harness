"""Pine importer mapping registry.

A registry of rules that map fully-qualified Pine calls (e.g. ``ta.sma``,
``strategy.entry``) to standard-node ``MappingResult`` records. Rules are
registered via :func:`register_pattern` and looked up at mapper time via
:func:`lookup_pattern`.

Each rule receives the AST ``Call`` node and returns a ``MappingResult``
describing the standard node type, its params, the input handles (each
mapping to the AST expression that feeds the handle), and any sweep
metadata extracted from ``input.*()`` declarations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from harness_core.pine_parser.ast_nodes import Call, MemberAccess, Ident


@dataclass
class MappingResult:
    node_type: str
    params: dict[str, Any] = field(default_factory=dict)
    # handle name -> AST node providing the source
    input_handles: dict[str, Any] = field(default_factory=dict)
    sweep_metadata: dict[str, dict] = field(default_factory=dict)


MappingRule = Callable[[Call], MappingResult]
_REGISTRY: dict[str, MappingRule] = {}


def register_pattern(pattern: str):
    """Decorator: register a rule for a fully-qualified Pine call name like 'ta.sma'."""
    def wrap(fn: MappingRule) -> MappingRule:
        _REGISTRY[pattern] = fn
        return fn
    return wrap


def _call_name(call: Call) -> Optional[str]:
    if isinstance(call.callee, MemberAccess) and isinstance(call.callee.obj, Ident):
        return f"{call.callee.obj.name}.{call.callee.member}"
    if isinstance(call.callee, Ident):
        return call.callee.name
    return None


def lookup_pattern(call: Call) -> Optional[MappingRule]:
    name = _call_name(call)
    return _REGISTRY.get(name) if name else None
