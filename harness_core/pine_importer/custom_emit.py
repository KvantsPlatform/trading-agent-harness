from __future__ import annotations

import uuid

from harness_core.pine_parser.ast_nodes import Assign, FuncDef, VarDecl
from harness_core.pine_importer.signature import free_vars, infer_output_type
from harness_core.pine_importer.render import render


def _new_id():
    return f"c_{uuid.uuid4().hex[:8]}"


def _udf_prelude(rhs, builtins: set[str], user_fns: dict[str, "FuncDef"]) -> str:
    """Return rendered UDF definitions (with trailing newline) that the
    custom-node snippet must inline so the runtime interpreter can
    resolve user-defined calls. Walks transitive UDF references — if
    UDF A calls UDF B, both are included.

    The order is "deepest first" so that when ``lower_program`` parses
    the snippet, any inner UDF is declared before the outer UDF that
    references it.
    """
    if not user_fns:
        return ""

    seen: set[str] = set()
    ordered: list[str] = []
    frontier = list(free_vars(rhs, builtins))
    while frontier:
        name = frontier.pop()
        if name in seen or name not in user_fns:
            continue
        seen.add(name)
        ordered.append(name)
        # Pull in transitive UDF references from this UDF's body.
        for stmt in user_fns[name].body:
            for child in free_vars(stmt, builtins, also_bound=set(user_fns[name].params)):
                if child in user_fns and child not in seen:
                    frontier.append(child)

    # Render deepest dependency first so outer UDFs see their inner
    # callees already defined in the snippet text.
    rendered = [render(user_fns[n]) for n in reversed(ordered)]
    return "\n".join(rendered) + "\n" if rendered else ""


def emit_custom_for_assign(stmt, builtins: set[str], reason: str,
                           input_meta: dict[str, dict] | None = None,
                           user_fns: dict[str, "FuncDef"] | None = None) -> dict:
    input_meta = input_meta or {}
    rhs = stmt.value if isinstance(stmt, (Assign, VarDecl)) else stmt
    target = stmt.target if isinstance(stmt, Assign) else (stmt.name if isinstance(stmt, VarDecl) else "_")

    user_fns = user_fns or {}
    prelude = _udf_prelude(rhs, builtins, user_fns)
    pine_snippet = prelude + render(stmt)
    # `free_vars` will pick up user-defined function names referenced as
    # callees (e.g. `mySmooth` in `sm = mySmooth(hlc3val, 14)`). The
    # `_udf_prelude` above inlines those FuncDefs into the snippet, so
    # they are NOT external inputs — listing them in `signature.inputs`
    # makes the engine wire a nonexistent upstream port and hand the
    # interpreter `NA` for a name that already resolves through dispatch.
    # Treat UDF names as "also_bound" so free_vars omits them.
    udf_names = set(user_fns.keys())
    raw_free = free_vars(rhs, builtins, also_bound=udf_names)
    referenced_inputs = {v for v in raw_free if v in input_meta}
    inputs = [{"name": v, "type": "series"} for v in sorted(raw_free - referenced_inputs)]
    output_type = infer_output_type(rhs)
    outputs = [{"name": target, "type": output_type}]

    # Lift any input.*() declarations whose vars appear in the snippet as sweep params.
    # They are runtime params, not upstream graph ports.
    params = {
        v: {
            "value": input_meta[v]["default"], "type": input_meta[v]["type"],
            **{k: input_meta[v][k] for k in ("min", "max", "step", "label") if k in input_meta[v]},
        }
        for v in referenced_inputs
    }

    return {
        "id": _new_id(), "type": "pine-custom",
        "position": {"x": 0, "y": 0},
        "data": {
            "pine_snippet": pine_snippet,
            "signature": {"inputs": inputs, "outputs": outputs},
            "params": params,
            "exec_mode": "interpreter",
            "exec_meta": {},
            "import_reason": reason,
            "display_name": target,
        },
    }
