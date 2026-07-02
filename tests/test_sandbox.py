from __future__ import annotations

import pytest

from harness_core.compiler.sandbox import SandboxError, validate_formula


def test_accepts_basic_math() -> None:
    validate_formula("(a - b) / (a + b)")
    validate_formula("abs(a - b) + min(c, d)")
    validate_formula("sqrt(a*a + b*b)")


def test_rejects_import() -> None:
    with pytest.raises(SandboxError):
        validate_formula("__import__('os').system('ls')")


def test_rejects_attribute_access() -> None:
    with pytest.raises(SandboxError):
        validate_formula("a.real")


def test_rejects_subscript() -> None:
    with pytest.raises(SandboxError):
        validate_formula("a[0]")


def test_rejects_disallowed_name() -> None:
    with pytest.raises(SandboxError):
        validate_formula("x + y")


def test_rejects_oversized_expression() -> None:
    with pytest.raises(SandboxError):
        validate_formula("a + " * 100 + "b")


def test_allows_small_constant_power() -> None:
    validate_formula("a ** 2")
    validate_formula("(a - b) ** 3")


def test_rejects_unbounded_power_dos() -> None:
    # Exponent tower — materialises an astronomically large int (CPU DoS).
    with pytest.raises(SandboxError):
        validate_formula("9 ** 9 ** 9 ** 9")


def test_rejects_large_constant_exponent() -> None:
    with pytest.raises(SandboxError):
        validate_formula("2 ** 64")


def test_rejects_variable_exponent() -> None:
    # `a ** b` with market-derived values can blow up just as badly.
    with pytest.raises(SandboxError):
        validate_formula("a ** b")
