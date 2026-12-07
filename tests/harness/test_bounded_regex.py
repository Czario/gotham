"""SEC-4 (D-99): a model-supplied search pattern cannot cause catastrophic
backtracking."""

from __future__ import annotations

import time

import pytest

from gotham.harness.tools.documents import (
    MAX_PATTERN_CHARS,
    MAX_SEARCH_LINE_CHARS,
    compile_search_pattern,
)


@pytest.mark.parametrize(
    "pattern",
    [
        r"Deloitte|Chief Executive Officer",
        r"Item\s+1A\.?\s+Risk Factors",
        r"[0-9]{1,3}(,[0-9]{3})+",  # a group with one quantifier is fine
        r"employees?",
        r"[^\]]+ end",
        r"[]a]{2}",
        r"(net (income|loss))?",
    ],
)
def test_safe_patterns_stay_regex(pattern):
    compiled, is_regex = compile_search_pattern(pattern)
    assert is_regex and compiled.flags & 2  # IGNORECASE


@pytest.mark.parametrize(
    "pattern",
    [
        r"(a+)+$",
        r"(a*)*b",
        r"(\w+\s?)+$",
        r"(a|aa)+$" + "x",  # quantified group of an alternation
        r"(x+){2,}",
        r"([a-z]+)*x",
        r"(\d{1,3})+",
        r"(a)\1",  # backreference
        r"(?=a)a",  # lookaround
        r"(?<!a)b",
        "x" * (MAX_PATTERN_CHARS + 1),
        r"([",  # invalid
    ],
)
def test_unsafe_patterns_become_literal(pattern):
    compiled, is_regex = compile_search_pattern(pattern)
    assert not is_regex
    assert compiled.search(f"before {pattern} after")


def test_grep_returns_fast_on_a_catastrophic_pattern():
    from gotham.application.company_profile.agent import build_profile_document_tools

    doc = "\n".join(["a" * 60 + "!"] * 50)
    grep = {t.name: t for t in build_profile_document_tools(doc, form_type="10-K")}[
        "grep"
    ]
    started = time.perf_counter()
    out = grep.invoke({"pattern": r"(a+)+$"})
    assert time.perf_counter() - started < 1.0
    assert out.startswith("No lines found")


def test_grep_only_searches_the_start_of_very_long_lines():
    from gotham.application.company_profile.agent import build_profile_document_tools

    doc = "short line\n" + "y" * MAX_SEARCH_LINE_CHARS + "NEEDLE"
    grep = {t.name: t for t in build_profile_document_tools(doc, form_type="10-K")}[
        "grep"
    ]
    assert grep.invoke({"pattern": "NEEDLE"}).startswith("No lines found")
    assert "Found 1" in grep.invoke({"pattern": "short"})


def test_profile_document_tool_edges():
    from gotham.application.company_profile.agent import build_profile_document_tools

    doc = "\n".join(f"line {i} hit" if i % 3 == 0 else f"line {i}" for i in range(400))
    tools = {t.name: t for t in build_profile_document_tools(doc, form_type="10-K")}
    assert tools["grep"].invoke({"pattern": "  "}).startswith("Empty pattern")
    many = tools["grep"].invoke(
        {"pattern": "hit", "context_lines": 0, "max_matches": 2}
    )
    assert "Found 134" in many and "more block" in many
    assert (
        tools["read_lines"]
        .invoke({"start": 500, "end": 600})
        .startswith("Invalid range")
    )
    clamped = tools["read_lines"].invoke({"start": 1, "end": 400})
    assert "line 0" in clamped and "line 300" not in clamped
