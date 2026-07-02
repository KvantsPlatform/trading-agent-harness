from __future__ import annotations

from harness_core.pine_parser.ast_nodes import (
    Ident, BinaryOp, UnaryOp, Call, MemberAccess, Index,
    Ternary, IfExpr, ForLoop, WhileLoop, Assign, VarDecl, FuncDef, Literal,
)


def free_vars(node, builtins: set[str], also_bound: set[str] | None = None) -> set[str]:
    bound = set(builtins) | (also_bound or set())
    out: set[str] = set()

    def visit(n, local_bound):
        if n is None or isinstance(n, Literal):
            return
        if isinstance(n, Ident):
            if n.name not in local_bound:
                out.add(n.name)
            return
        if isinstance(n, MemberAccess):
            visit(n.obj, local_bound)
            return
        if isinstance(n, ForLoop):
            visit(n.start, local_bound)
            visit(n.end, local_bound)
            inner = local_bound | {n.var}
            for s in n.body:
                visit(s, inner)
            return
        if isinstance(n, FuncDef):
            inner = local_bound | set(n.params)
            for s in n.body:
                visit(s, inner)
            return
        if isinstance(n, (Assign, VarDecl)):
            visit(n.value, local_bound)
            return
        if isinstance(n, Call):
            visit(n.callee, local_bound)
            for a in n.args:
                visit(a, local_bound)
            for kw in n.kwargs.values():
                visit(kw, local_bound)
            return
        for attr in ("left", "right", "operand", "cond", "then", "other",
                     "target", "index"):
            if hasattr(n, attr):
                child = getattr(n, attr)
                if isinstance(child, list):
                    for c in child:
                        visit(c, local_bound)
                else:
                    visit(child, local_bound)

    visit(node, bound)
    return out


_COMPARISON_OPS = {"<", "<=", ">", ">=", "==", "!="}
_BOOLEAN_OPS = {"and", "or"}
_SERIES_IDENTS = {"close", "open", "high", "low", "volume"}


def infer_output_type(node) -> str:
    if isinstance(node, Literal):
        return "scalar"
    if isinstance(node, Ident):
        return "series" if node.name in _SERIES_IDENTS else "scalar"
    if isinstance(node, BinaryOp):
        if node.op in _COMPARISON_OPS or node.op in _BOOLEAN_OPS:
            return "condition"
        # Arithmetic — bubble up: series + scalar = series
        lt, rt = infer_output_type(node.left), infer_output_type(node.right)
        return "series" if "series" in (lt, rt) else "scalar"
    if isinstance(node, Call):
        # ta.* and most function calls return series
        return "series"
    return "scalar"
