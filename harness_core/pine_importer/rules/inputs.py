"""Lift ``input.*()`` declarations into sweep metadata.

Pine scripts declare tunable parameters via ``input.int(...)``,
``input.float(...)``, etc. The importer captures these as sweep-ready
parameter metadata that the IR's ``tunable_params`` channel can consume.
"""
from __future__ import annotations

from harness_core.pine_parser.ast_nodes import Call, MemberAccess, Ident, Literal


_TYPES = {
    "int": "int",
    "float": "float",
    "bool": "bool",
    "string": "string",
    "timeframe": "string",
    "symbol": "string",
    "session": "string",
    "source": "string",
    "color": "string",
}


def lift_input(call: Call) -> dict:
    """Convert an ``input.*()`` call into ``{default, type, min, max, step, label}``.

    Raises ``ValueError`` if the call is not an ``input.<type>`` member call.
    """
    if not isinstance(call.callee, MemberAccess):
        raise ValueError("not an input.* call")
    if not isinstance(call.callee.obj, Ident) or call.callee.obj.name != "input":
        raise ValueError("not an input.* call")
    pine_type = call.callee.member
    out: dict = {"type": _TYPES.get(pine_type, "string")}
    if call.args:
        out["default"] = call.args[0].value if isinstance(call.args[0], Literal) else None
    if len(call.args) >= 2 and isinstance(call.args[1], Literal):
        out["label"] = call.args[1].value
    for kw in ("minval", "maxval", "step"):
        if kw in call.kwargs and isinstance(call.kwargs[kw], Literal):
            mapped = {"minval": "min", "maxval": "max", "step": "step"}[kw]
            out[mapped] = call.kwargs[kw].value
    return out
