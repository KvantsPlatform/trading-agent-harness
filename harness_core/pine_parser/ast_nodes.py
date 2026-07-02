# backend/app/pine_parser/ast_nodes.py
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Node:
    line: int
    col: int


@dataclass
class Literal(Node):
    value: Any  # int | float | bool | str | None (na)


@dataclass
class Ident(Node):
    name: str


@dataclass
class BinaryOp(Node):
    op: str
    left: Node
    right: Node


@dataclass
class UnaryOp(Node):
    op: str
    operand: Node


@dataclass
class Call(Node):
    callee: Node
    args: list[Node] = field(default_factory=list)
    kwargs: dict[str, Node] = field(default_factory=dict)


@dataclass
class MemberAccess(Node):
    obj: Node
    member: str


@dataclass
class Index(Node):
    target: Node
    index: Node


@dataclass
class Ternary(Node):
    cond: Node
    then: Node
    other: Node


@dataclass
class IfExpr(Node):
    cond: Node
    then: list[Node]
    other: list[Node]


@dataclass
class ForLoop(Node):
    var: str
    start: Node
    end: Node
    body: list[Node]


@dataclass
class WhileLoop(Node):
    cond: Node
    body: list[Node]


@dataclass
class SwitchCase(Node):
    pattern: Optional[Node]  # None for default
    body: Node


@dataclass
class Switch(Node):
    value: Optional[Node]
    cases: list[SwitchCase]
    default: Optional[Node]


@dataclass
class Assign(Node):
    target: str
    value: Node
    is_walrus: bool


@dataclass
class VarDecl(Node):
    name: str
    value: Node
    is_varip: bool


@dataclass
class FuncDef(Node):
    name: str
    params: list[str]
    body: list[Node]


@dataclass
class Program(Node):
    stmts: list[Node]
