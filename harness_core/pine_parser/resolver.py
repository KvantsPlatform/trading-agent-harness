# backend/app/pine_parser/resolver.py
from dataclasses import dataclass, field
from .ast_nodes import (
    Program, Assign, VarDecl, FuncDef, Node,
    Ident, BinaryOp, UnaryOp, Call, MemberAccess, Index,
    Ternary, IfExpr, ForLoop, WhileLoop, Switch, Literal,
)


@dataclass
class DeclTable:
    variables: dict[str, Node] = field(default_factory=dict)
    functions: dict[str, FuncDef] = field(default_factory=dict)


def collect_decls(prog: Program) -> DeclTable:
    table = DeclTable()
    for stmt in prog.stmts:
        if isinstance(stmt, FuncDef):
            table.functions[stmt.name] = stmt
        elif isinstance(stmt, (Assign, VarDecl)):
            name = stmt.target if isinstance(stmt, Assign) else stmt.name
            table.variables[name] = stmt
    return table


def find_unbound_refs(prog, decls, builtins) -> list[Ident]:
    bound = set(decls.variables) | set(decls.functions) | set(builtins)
    unbound: list[Ident] = []

    def visit(n, local_bound):
        if n is None or isinstance(n, Literal):
            return
        if isinstance(n, Ident):
            # Only top-level identifier; MemberAccess obj traversed separately
            if n.name not in local_bound:
                unbound.append(n)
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
        # Recurse into all child fields
        for attr in ("left", "right", "operand", "callee", "cond",
                     "then", "other", "target", "index", "value"):
            if hasattr(n, attr):
                child = getattr(n, attr)
                if isinstance(child, list):
                    for c in child:
                        visit(c, local_bound)
                else:
                    visit(child, local_bound)
        if isinstance(n, Call):
            for a in n.args:
                visit(a, local_bound)
            for kw in n.kwargs.values():
                visit(kw, local_bound)

    for stmt in prog.stmts:
        visit(stmt, bound)
    return unbound
