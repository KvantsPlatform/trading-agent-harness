from __future__ import annotations

import uuid
from typing import Any

from harness_core.engine.pine_interp.interpreter import CustomNodeInterpreter
from harness_core.pine_importer.rules.inputs import lift_input
from harness_core.pine_importer.render import render
from harness_core.pine_importer.signature import free_vars, infer_output_type
from harness_core.pine_parser.ast_nodes import Assign, Call, FuncDef, Ident, MemberAccess, Node, Program, VarDecl
from harness_core.pine_parser.lexer import tokenize
from harness_core.pine_parser.parser import Parser

# Keep the preview/create helpers self-contained. Router imports also register
# these builtins, but direct use in tests and worker jobs should behave the
# same way.
import harness_core.engine.pine_interp.builtins.math  # noqa: F401
import harness_core.engine.pine_interp.builtins.pine  # noqa: F401
import harness_core.engine.pine_interp.builtins.ta  # noqa: F401


PRICE_SERIES = {"open", "high", "low", "close", "volume"}
DERIVED_PRICE_SERIES = {"hl2", "hlc3", "ohlc4", "ta.tr"}
CUSTOM_NODE_BUILTINS = {
    "ta",
    "math",
    "str",
    "color",
    "input",
    "request",
    "strategy",
    "syminfo",
    "barstate",
    "timeframe",
    "alert",
    "true",
    "false",
    "na",
    "nz",
    "fixnan",
    "bar_index",
    "time",
    "timenow",
}


def build_custom_node(
    pine_snippet: str,
    *,
    display_name: str | None = None,
    node_id: str | None = None,
    position: dict[str, Any] | None = None,
    import_reason: str = "Manual custom Pine node",
) -> dict[str, Any]:
    params = infer_custom_node_params(
        pine_snippet,
        display_name=display_name,
        import_reason=import_reason,
    )
    return {
        "id": node_id or f"pine_custom_{uuid.uuid4().hex[:8]}",
        "type": "pine-custom",
        "position": _position(position),
        "data": {"params": params},
    }


def infer_custom_node_params(
    pine_snippet: str,
    *,
    display_name: str | None = None,
    import_reason: str = "Manual custom Pine node",
) -> dict[str, Any]:
    snippet = pine_snippet.strip()
    if not snippet:
        raise ValueError("Custom Pine snippet is empty")

    prog = Parser(tokenize(snippet)).parse_program()
    signature, runtime_params, output_name = infer_custom_signature(prog)
    runtime_snippet = _runtime_snippet(prog)
    params = {
        "display_name": (display_name or output_name or "Pine Custom").strip() or "Pine Custom",
        "pine_snippet": runtime_snippet,
        "source_pine": snippet,
        "signature": signature,
        "params": runtime_params,
        "exec_mode": "interpreter",
        "exec_meta": {},
        "import_reason": import_reason,
    }

    # Constructing the interpreter lowers the snippet and rejects unsupported
    # calls before a user can save a node that will fail every backtest bar.
    CustomNodeInterpreter(
        node_id="_preview",
        snippet=runtime_snippet,
        inputs=signature["inputs"],
        outputs=signature["outputs"],
    )
    return params


def infer_custom_signature(prog: Program) -> tuple[dict[str, Any], dict[str, Any], str]:
    function_names = {stmt.name for stmt in prog.stmts if isinstance(stmt, FuncDef)}
    bound = set(CUSTOM_NODE_BUILTINS) | set(function_names)
    input_meta: dict[str, dict[str, Any]] = {}
    free: set[str] = set()
    last_output_name: str | None = None
    last_output_expr: Node | None = None

    for stmt in prog.stmts:
        if isinstance(stmt, FuncDef):
            continue

        if isinstance(stmt, Call) and _is_ignored_runtime_call(stmt):
            continue

        if isinstance(stmt, (Assign, VarDecl)):
            name = stmt.target if isinstance(stmt, Assign) else stmt.name
            value = stmt.value
            if _is_input_call(value):
                input_meta[name] = lift_input(value)
                bound.add(name)
                continue
            free.update(free_vars(value, bound, also_bound=set(function_names)))
            bound.add(name)
            last_output_name = name
            last_output_expr = value
            continue

        free.update(free_vars(stmt, bound, also_bound=set(function_names)))

    if not last_output_name or last_output_expr is None:
        raise ValueError("Custom Pine snippet must assign at least one output, for example: signal = close > open")

    external_inputs = sorted(name for name in free if name not in input_meta and name not in function_names)
    inputs = [{"name": name, "type": _port_type(name)} for name in external_inputs]
    outputs = [{"name": last_output_name, "type": _output_type(last_output_expr)}]

    params: dict[str, Any] = {}
    for name, meta in input_meta.items():
        value = {"value": meta.get("default"), "type": meta.get("type", "string")}
        for key in ("min", "max", "step", "label"):
            if key in meta:
                value[key] = meta[key]
        params[name] = value

    return {"inputs": inputs, "outputs": outputs}, params, last_output_name


def _runtime_snippet(prog: Program) -> str:
    """Render only executable expression code for the runtime interpreter.

    Users often paste Pine snippets with ``input.*`` knobs and an ``indicator``
    header. ``input.*`` declarations become graph params, so keeping the call in
    the runtime snippet would either fail to lower or overwrite sweep values
    with defaults on every bar.
    """
    lines: list[str] = []
    for stmt in prog.stmts:
        if isinstance(stmt, (Assign, VarDecl)) and _is_input_call(stmt.value):
            continue
        if isinstance(stmt, Call) and _is_ignored_runtime_call(stmt):
            continue
        lines.append(render(stmt))
    return "\n".join(lines).strip()


def _is_input_call(expr: Node) -> bool:
    return (
        isinstance(expr, Call)
        and isinstance(expr.callee, MemberAccess)
        and isinstance(expr.callee.obj, Ident)
        and expr.callee.obj.name == "input"
    )


def _is_ignored_runtime_call(expr: Call) -> bool:
    name = _call_name(expr)
    return (
        name in {
            "strategy",
            "indicator",
            "plot",
            "plotshape",
            "plotchar",
            "plotcandle",
            "barcolor",
            "bgcolor",
            "fill",
            "hline",
            "alert",
            "alertcondition",
        }
        or bool(name and (
            name.startswith("table.")
            or name.startswith("label.")
            or name.startswith("line.")
            or name.startswith("box.")
        ))
    )


def _call_name(call: Call) -> str:
    if isinstance(call.callee, MemberAccess) and isinstance(call.callee.obj, Ident):
        return f"{call.callee.obj.name}.{call.callee.member}"
    if isinstance(call.callee, Ident):
        return call.callee.name
    return "custom"


def _port_type(name: str) -> str:
    if name in PRICE_SERIES or name in DERIVED_PRICE_SERIES:
        return "ohlcv"
    return "scalar"


def _output_type(expr: Node) -> str:
    inferred = infer_output_type(expr)
    if inferred in {"condition", "boolean"}:
        return "boolean"
    return "scalar"


def _position(position: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(position, dict):
        return {"x": 420, "y": 160}
    x = position.get("x")
    y = position.get("y")
    return {
        "x": int(x) if isinstance(x, (int, float)) else 420,
        "y": int(y) if isinstance(y, (int, float)) else 160,
    }
