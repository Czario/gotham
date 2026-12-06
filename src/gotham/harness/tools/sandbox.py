"""Sandboxed helpers for tools (Stage 4, C6): a safe arithmetic evaluator,
and (SEC-3, D-71) ``jailed_path`` for names that come from outside.

``evaluate_arithmetic`` parses an expression with ``ast`` and evaluates only
numbers, ``+ - * /`` and unary ``+ -``: no names, calls, attributes or
imports, so model-supplied text cannot run code. ``ArithmeticRules`` holds the
per-tool differences (number type, which error is raised, evaluation order)
so each calculator tool keeps its exact replies.
"""

from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Union


class UnsafePathError(ValueError):
    """A name from outside does not fit its pattern or leaves its directory."""


def jailed_path(root: Union[str, Path], name: Any, *, pattern: re.Pattern[str]) -> Path:
    """``root / name``, only if it is safe to read or delete.

    *name* must match *pattern* in full (so no separators unless the pattern
    allows them), and the path with symlinks resolved must lie inside the
    resolved *root*. Returns the path as joined, not resolved, so callers see
    the same path text as before. Raises ``UnsafePathError`` otherwise.
    """
    text = name if isinstance(name, str) else str(name)
    if not text or not pattern.fullmatch(text):
        raise UnsafePathError(f"name {text!r} does not match {pattern.pattern}")
    joined = Path(root) / text
    real_root = Path(root).resolve()
    real = joined.resolve()
    if real == real_root or not real.is_relative_to(real_root):
        raise UnsafePathError(f"{text!r} resolves outside {real_root}")
    return joined


BINARY_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _unsupported_operator(op: ast.AST) -> Exception:
    return ValueError(f"unsupported operator: {ast.dump(op)}")


def _unsupported_unary(op: ast.AST) -> Exception:
    return ValueError("unsupported unary operator")


def _unsupported_node(node: ast.AST) -> Exception:
    return ValueError(f"unsupported expression: {type(node).__name__}")


@dataclass(frozen=True)
class ArithmeticRules:
    """How one calculator evaluates and reports errors."""

    number: Callable[[Any], Any] = field(default=lambda v: v)
    """Applied to every numeric literal (e.g. ``float``)."""
    operands_first: bool = False
    """Evaluate both operands before checking the operator is allowed."""
    unsupported_binary: Callable[[ast.AST], Exception] = _unsupported_operator
    unsupported_unary: Callable[[ast.AST], Exception] = _unsupported_unary
    unsupported_node: Callable[[ast.AST], Exception] = _unsupported_node


def evaluate_arithmetic(expression: str, rules: ArithmeticRules) -> Any:
    """Evaluate *expression*; raise ``SyntaxError`` or the rules' errors."""
    tree = ast.parse(expression, mode="eval")

    def visit(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return rules.number(node.value)
        if isinstance(node, ast.BinOp):
            op = BINARY_OPS.get(type(node.op))
            if rules.operands_first:
                left, right = visit(node.left), visit(node.right)
                if op is None:
                    raise rules.unsupported_binary(node.op)
                return op(left, right)
            if op is None:
                raise rules.unsupported_binary(node.op)
            return op(visit(node.left), visit(node.right))
        if isinstance(node, ast.UnaryOp):
            op1 = UNARY_OPS.get(type(node.op))
            if rules.operands_first:
                operand = visit(node.operand)
                if op1 is None:
                    raise rules.unsupported_unary(node.op)
                return op1(operand)
            if op1 is None:
                raise rules.unsupported_unary(node.op)
            return op1(visit(node.operand))
        raise rules.unsupported_node(node)

    return visit(tree.body)
