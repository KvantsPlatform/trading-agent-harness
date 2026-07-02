"""Classify ``request.security(...)`` calls for MTF (multi-timeframe) support.

v1 supports only same-symbol MTF (``syminfo.tickerid`` as the symbol arg) with a
literal timeframe string. Other shapes (different symbol, dynamic timeframe) are
flagged ``supported=False`` so the mapper can defer them to v1.5 LLM-codegen.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from harness_core.pine_parser.ast_nodes import Call, MemberAccess, Ident, Literal


@dataclass
class MtfResult:
    supported: bool
    timeframe: Optional[str] = None
    inner_expr: Optional[Any] = None
    reason: Optional[str] = None


def classify_request_security(call: Call) -> MtfResult:
    symbol = call.args[0]
    tf = call.args[1]
    inner = call.args[2] if len(call.args) >= 3 else None

    # Check symbol — must be syminfo.tickerid for same-symbol MTF
    is_self = (
        isinstance(symbol, MemberAccess)
        and isinstance(symbol.obj, Ident)
        and symbol.obj.name == "syminfo"
        and symbol.member == "tickerid"
    )
    if not is_self:
        return MtfResult(
            supported=False,
            reason="request.security with different symbol — defer to v1.5 LLM-codegen",
        )

    if not isinstance(tf, Literal):
        return MtfResult(
            supported=False,
            reason="request.security with dynamic timeframe — defer to v1.5",
        )

    return MtfResult(supported=True, timeframe=str(tf.value), inner_expr=inner)
