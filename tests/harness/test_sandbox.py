"""harness/tools/sandbox.py: the one safe arithmetic evaluator (C6)."""

from __future__ import annotations

import ast

import pytest

from gotham.harness.tools.sandbox import ArithmeticRules, evaluate_arithmetic


def _plain(expr: str, **rules):
    return evaluate_arithmetic(expr, ArithmeticRules(**rules))


@pytest.mark.parametrize(
    ("expr", "value"),
    [("1 + 2 * 3", 7), ("7 / 2", 3.5), ("-(4)", -4), ("+-3", -3), ("2.5 * 2", 5.0)],
)
def test_arithmetic(expr, value):
    assert _plain(expr) == value


def test_constants_can_be_converted():
    assert type(_plain("2 + 3", number=float)) is float


@pytest.mark.parametrize(
    "expr", ["x + 1", "__import__('os')", "'a'", "open('/etc/passwd')", "[1]"]
)
def test_names_calls_and_other_nodes_are_refused(expr):
    with pytest.raises(ValueError, match="unsupported expression"):
        _plain(expr)


@pytest.mark.parametrize("expr", ["2 ** 10", "3 % 2", "10 // 3", "1 << 2"])
def test_other_binary_operators_are_refused(expr):
    with pytest.raises(ValueError, match="unsupported operator"):
        _plain(expr)


@pytest.mark.parametrize("expr", ["not 1", "~1"])
def test_other_unary_operators_are_refused(expr):
    with pytest.raises(ValueError, match="unsupported unary operator"):
        _plain(expr)


def test_operands_first_or_operator_first():
    # default: the operator is checked before its operands are evaluated
    with pytest.raises(ValueError, match="unsupported operator"):
        _plain("(1/0) ** 2")
    with pytest.raises(ZeroDivisionError):
        _plain("(1/0) ** 2", operands_first=True)


def test_error_hooks_choose_the_exception():
    rules = ArithmeticRules(
        unsupported_binary=lambda op: ValueError(f"no {ast.dump(op)}"),
        unsupported_unary=lambda op: ValueError("no unary"),
        unsupported_node=lambda node: ValueError(f"no {type(node).__name__}"),
    )
    for expr, msg in [("2 ** 1", "no Pow()"), ("~1", "no unary"), ("x", "no Name")]:
        with pytest.raises(ValueError, match=msg):
            evaluate_arithmetic(expr, rules)


def test_syntax_errors_propagate():
    with pytest.raises(SyntaxError):
        _plain("1 +")
