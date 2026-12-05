"""Pin the pure helpers inside the two agent loops before C7 replaces the loops.

CURRENT behavior, right or wrong: the step summaries the filings loop logs,
which tool results count as "non-resolving", the filings JSON-object parser
and the earnings number coercion (sign guardrail).
"""

from __future__ import annotations

import pytest

from gotham.harness.loop import earnings_loop, filings_loop


@pytest.mark.parametrize(
    ("tool", "result", "seconds", "summary"),
    [
        ("x", "Tool error: boom", 0.5, "✗ Tool error: boom (0.50s)"),
        (
            "query_hierarchy_diff",
            "SUMMARY: 3 changes\nmore",
            1.25,
            "✓ query_hierarchy_diff in 1.2s — 3 changes",
        ),
        ("query_hierarchy_diff", "nothing", 0.1, "✓ query_hierarchy_diff in 0.10s"),
        (
            "query_filing_hierarchy",
            "a\n\nb\n",
            0.2,
            "✓ query_filing_hierarchy in 0.20s (2 lines)",
        ),
        (
            "query_stored_hierarchy",
            "a\nb\nc",
            2.0,
            "✓ query_stored_hierarchy in 2.0s (3 lines)",
        ),
        (
            "preview_hierarchy",
            "ok: no duplicate paths",
            0.1,
            "✓ preview_hierarchy in 0.10s — ✓ clean",
        ),
        (
            "preview_hierarchy",
            "bad",
            0.1,
            "✓ preview_hierarchy in 0.10s — ⚠ check failures",
        ),
        ("decide_mapping", "MAPPED x\ny", 0.1, "✓ decide_mapping in 0.10s — MAPPED x"),
        (
            "propose_hierarchy",
            "Saved\nLinter passed",
            0.1,
            "✓ propose_hierarchy in 0.10s — Saved, linter passed",
        ),
        (
            "propose_hierarchy",
            "Saved\nLinter found 2",
            0.1,
            "✓ propose_hierarchy in 0.10s — Saved, linter warnings found",
        ),
        ("propose_hierarchy", "Saved", 0.1, "✓ propose_hierarchy in 0.10s — Saved"),
        (
            "lint_hierarchy",
            "FINDINGS: 1\nz",
            0.1,
            "✓ lint_hierarchy in 0.10s — FINDINGS: 1",
        ),
        ("other", {"a": 1}, 3.0, "✓ other in 3.0s"),
    ],
)
def test_filings_tool_summaries(tool, result, seconds, summary):
    assert filings_loop._summarize_tool_result(tool, result, seconds) == summary


@pytest.mark.parametrize(
    ("tool", "result", "non_resolving"),
    [
        ("x", {"a": 1}, False),
        ("x", "fine", False),
        ("x", "Error: y", True),
        ("x", "  Warning: w", True),
        ("check_hierarchy", "FINDINGS: a", True),
        ("preview_hierarchy", "CHECK FAILURES", True),
        ("check_signs", "2 sign violation(s) remaining", True),
        ("search", "No lines found", True),
        ("read_lines", "Invalid range", True),
        ("query_statement_rows", "No numeric rows", True),
    ],
)
def test_filings_non_resolving_results(tool, result, non_resolving):
    assert filings_loop._is_non_resolving_tool_result(tool, result) is non_resolving


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        (None, None),
        ("", None),
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ('Here: {"a": {"b": 2}} thanks', {"a": {"b": 2}}),
        ("{bad}", None),
        ("[1,2]", None),
    ],
)
def test_filings_parse_json_object(raw, parsed):
    assert filings_loop.parse_json_object(raw) == parsed


@pytest.mark.parametrize(
    ("value", "number"),
    [
        (True, None),
        (3, 3.0),
        (2.5, 2.5),
        (None, None),
        ("", None),
        ("  ", None),
        ("$ (1,234)", -1234.0),
        ("(-667,172)", -667172.0),
        ("-1,234", -1234.0),
        ("€1 234", 1234.0),
        ("abc", None),
        ("()", None),
    ],
)
def test_earnings_coerce_number(value, number):
    assert earnings_loop._coerce_number(value) == number
