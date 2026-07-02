from __future__ import annotations

import ast

ALLOWED_NAMES = {"a", "b", "c", "d"}
ALLOWED_CALLS = {"abs", "min", "max", "sqrt", "log", "exp", "sin", "cos"}
ALLOWED_NODE_TYPES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Call,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Pow,
    ast.USub,
    ast.UAdd,
    ast.Mod,
)


# Exponentiation is allowed only with a small constant exponent. An unbounded
# `**` (e.g. `9**9**9**9`, well under 200 chars, or `a**b` where `b` is a
# large market value) materialises an astronomically large integer and pins a
# CPU — a denial-of-service on the backtest / paper-runner worker that
# evaluates these per bar.
MAX_POW_EXPONENT = 8


class SandboxError(Exception):
    pass


def _constant_exponent(node: ast.expr) -> float | None:
    """Return the numeric value of a constant (optionally unary-signed)
    exponent node, or None if the exponent is not a plain numeric constant."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = _constant_exponent(node.operand)
        if inner is not None:
            return -inner if isinstance(node.op, ast.USub) else inner
    return None


def validate_formula(expr: str) -> None:
    if len(expr) > 200:
        raise SandboxError("Expression exceeds 200 characters")

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise SandboxError(f"Syntax error: {e}") from e

    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_NODE_TYPES):
            raise SandboxError(f"Disallowed AST node: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id not in ALLOWED_NAMES and node.id not in ALLOWED_CALLS:
            raise SandboxError(f"Disallowed name: {node.id}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_CALLS:
                raise SandboxError("Only whitelisted calls permitted")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            exponent = _constant_exponent(node.right)
            if exponent is None:
                raise SandboxError("Exponent must be a constant number")
            if abs(exponent) > MAX_POW_EXPONENT:
                raise SandboxError(f"Exponent magnitude exceeds {MAX_POW_EXPONENT}")
