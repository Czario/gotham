"""Exact replies of the three document-navigation tool sets (C6 proof).

MD&A tools (guidance), earnings pi tools and company-profile tools each had
their own read_lines/search/grep. C6 moved them onto shared helpers in
``harness/tools/documents.py``; this golden was recorded before that change.
"""

from __future__ import annotations

from gotham.application.company_profile.agent import build_profile_document_tools
from gotham.application.earnings.tools import build_pi_tools
from gotham.harness.tools.documents import build_mda_tools
from tests.support.golden import assert_golden_json

_DOC = "\n".join(
    [
        "Item 7. Management's Discussion and Analysis",
        "",
        "Revenue grew 12% to $1,234 million in fiscal 2024.",
        "  Gross margin expanded on lower freight costs.",
        "We expect revenue growth of 5% to 7% in fiscal 2025.",
        "x" * 600,
    ]
    + [f"filler line {i} about operations and liquidity" for i in range(40)]
    + [
        "Outlook: we anticipate capital expenditures of about $300 million.",
        "Revenue guidance excludes acquisitions.",
        "Liquidity and Capital Resources",
        "Cash flow from operations was $2.1 billion.",
    ]
)

_CALLS = {
    "read_lines": [
        {"start": 1, "end": 3},
        {"start": 5, "end": 7},
        {"start": 0, "end": 2},
        {"start": 3, "end": 1},
        {"start": 40, "end": 999},
        {"start": 1, "end": 300},
    ],
    "search": [
        {"query": "revenue"},
        {"query": "revenue growth", "context_lines": 1},
        {"query": "capital expenditures", "context_lines": 0},
        {"query": "filler", "context_lines": 0},
        {"query": "filler line 3", "context_lines": 2},
        {"query": "nothing-here"},
        {"query": "   "},
        {"query": "Cash", "context_lines": -1},
    ],
    "grep": [
        {"pattern": "revenue"},
        {"pattern": "rev.*grow", "context_lines": 0},
        {"pattern": "[unclosed"},
        {"pattern": "filler", "context_lines": 0, "max_matches": 3},
        {"pattern": "filler", "context_lines": 50, "max_matches": 99},
        {"pattern": "   "},
        {"pattern": "nothing-here"},
    ],
    "get_document_info": [{}],
}


def _replies(tools) -> dict:
    out = {}
    for t in tools:
        for i, args in enumerate(_CALLS.get(t.name, [])):
            out[f"{t.name}#{i} {args}"] = t.invoke(args)
    return out


def test_document_tool_replies():
    doc_map = [{"line_start": 40, "line_end": 50, "exhibit": "EX-99.1"}]
    earnings = [
        t
        for t in build_pi_tools(_DOC, document_map=doc_map)
        if t.name in ("read_lines", "search")
    ]
    assert_golden_json(
        "tools/document_tool_replies.json",
        {
            "mda": _replies(build_mda_tools(_DOC)),
            "earnings": _replies(earnings),
            "company_profile": _replies(build_profile_document_tools(_DOC, "10-K")),
            "company_profile_empty": _replies(build_profile_document_tools("", "20-F")),
        },
    )
