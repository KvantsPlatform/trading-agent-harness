from __future__ import annotations

from harness_core.pine_parser.ast_nodes import (
    Literal, Ident, BinaryOp, UnaryOp, Call, MemberAccess, Index,
    Ternary, IfExpr, ForLoop, WhileLoop, Assign, VarDecl, FuncDef, Switch,
)


def render(node, indent: int = 0) -> str:
    pad = "    " * indent
    if isinstance(node, Literal):
        v = node.value
        if v is None:
            return "na"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, str):
            return f'"{v}"'
        return str(v)
    if isinstance(node, Ident):
        return node.name
    if isinstance(node, MemberAccess):
        return f"{render(node.obj)}.{node.member}"
    if isinstance(node, Index):
        return f"{render(node.target)}[{render(node.index)}]"
    if isinstance(node, UnaryOp):
        return f"{node.op} {render(node.operand)}" if node.op == "not" else f"{node.op}{render(node.operand)}"
    if isinstance(node, BinaryOp):
        return f"{render(node.left)} {node.op} {render(node.right)}"
    if isinstance(node, Ternary):
        return f"{render(node.cond)} ? {render(node.then)} : {render(node.other)}"
    if isinstance(node, Call):
        args = [render(a) for a in node.args]
        kwargs = [f"{k}={render(v)}" for k, v in node.kwargs.items()]
        return f"{render(node.callee)}({', '.join(args + kwargs)})"
    if isinstance(node, Assign):
        op = ":=" if node.is_walrus else "="
        return f"{pad}{node.target} {op} {render(node.value)}"
    if isinstance(node, VarDecl):
        kw = "varip" if node.is_varip else "var"
        return f"{pad}{kw} {node.name} = {render(node.value)}"
    if isinstance(node, FuncDef):
        head = f"{pad}{node.name}({', '.join(node.params)}) =>"
        if len(node.body) == 1:
            return f"{head} {render(node.body[0])}"
        body_lines = "\n".join(render(s, indent + 1) for s in node.body)
        return f"{head}\n{body_lines}"
    if isinstance(node, IfExpr):
        then = "\n".join(render(s, indent + 1) for s in node.then)
        head = f"{pad}if {render(node.cond)}\n{then}"
        if node.other:
            other = "\n".join(render(s, indent + 1) for s in node.other)
            return f"{head}\n{pad}else\n{other}"
        return head
    if isinstance(node, ForLoop):
        body = "\n".join(render(s, indent + 1) for s in node.body)
        return f"{pad}for {node.var} = {render(node.start)} to {render(node.end)}\n{body}"
    if isinstance(node, WhileLoop):
        body = "\n".join(render(s, indent + 1) for s in node.body)
        return f"{pad}while {render(node.cond)}\n{body}"
    if isinstance(node, Switch):
        # Simplified — not pixel-perfect for v1
        return f"{pad}switch {render(node.value) if node.value else ''}"
    return f"/* unrendered: {type(node).__name__} */"
