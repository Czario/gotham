"""XBRL review tools for the P4 agent node.

Tools inspect in-memory values and never modify them.
"""

from __future__ import annotations

import ast
from typing import Any

from gotham.harness.tools.schema import tool

from gotham.harness.tools.sandbox import ArithmeticRules, evaluate_arithmetic


def _concept_rows(bundles: list[Any]) -> list[dict[str, Any]]:
    rows = []
    for bundle in bundles:
        for item in getattr(bundle, "concepts", None) or []:
            if not isinstance(item, dict):
                continue
            rows.append(
                {
                    "statement_type": getattr(bundle, "statement_type", ""),
                    "concept": item.get("concept"),
                    "label": item.get("label"),
                    "value": item.get("value"),
                    "period": item.get("period"),
                    "path": item.get("path"),
                    "order_key": item.get("order_key"),
                    "unit": item.get("unit"),
                    "fact_id": item.get("fact_id"),
                }
            )
    return rows


def _unsupported(_node: ast.AST) -> Exception:
    return ValueError("unsupported arithmetic expression")


_REVIEW_CALCULATOR = ArithmeticRules(
    number=float,
    unsupported_binary=_unsupported,
    unsupported_unary=_unsupported,
    unsupported_node=_unsupported,
)


def _safe_arithmetic(expression: str) -> float:
    """Evaluate +, -, *, / and parentheses with no names/calls/imports."""
    return float(evaluate_arithmetic(expression.replace(",", ""), _REVIEW_CALCULATOR))


def build_review_tools(bundles: list[Any]) -> list[Any]:
    """Build the scoped tools available to one review turn."""
    rows = _concept_rows(bundles)

    @tool
    def query_concepts(query: str = "") -> str:
        """List in-memory XBRL concepts, values, paths and periods.

        Use this to inspect the exact facts that the validator flagged. The
        query is an optional case-insensitive concept/label filter.
        """
        q = (query or "").lower().strip()
        selected = [r for r in rows if not q or q in str(r).lower()]
        return str(selected[:100])

    @tool
    def query_values(concept: str) -> str:
        """Return all in-memory values for an exact concept name."""
        selected = [r for r in rows if r.get("concept") == concept]
        return str(selected)

    @tool
    def verify_math(expression: str) -> str:
        """Evaluate a simple arithmetic expression exactly and return the result."""
        try:
            return str(_safe_arithmetic(expression))
        except Exception as exc:  # noqa: BLE001
            return f"Error: {exc}"

    return [query_concepts, query_values, verify_math]
