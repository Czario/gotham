"""SEC-1b (D-98): a value read from the filing must be printed in the lines
the agent cited (deterministic, no model)."""

from __future__ import annotations

import pytest

from gotham.application.earnings.evidence import value_in_cited_lines

DOC = [
    "ACME CORP",  # 1
    "Three Months Ended March 31, 2026",  # 2
    "Revenue                $ 1,234.5",  # 3
    "Cost of revenue          (700)",  # 4
    "Net income               534",  # 5
    "Shares (in thousands)  12,345,678",  # 6
    "EPS                     0.43",  # 7
]


@pytest.mark.parametrize(
    ("value", "lines", "expected"),
    [
        (1234.5, [3, 3], True),
        ("1,234.5", [3, 3], True),
        (-700, [4, 4], True),  # printed in parentheses
        (534, [5, 5], True),
        (534, [3, 3], True),  # within the 2-line slack
        (12345678, [6, 6], True),
        (0.43, [7, 7], True),
        (1_234_500_000, [3, 3], True),  # parser applied "in millions"
        (700_000, [4, 4], True),  # "in thousands"
        (534_000_000_000, [5, 5], True),  # "in billions"
        (999_000_000, [3, 5], False),
        (999, [3, 5], False),
        (34, [5, 5], False),  # digits of 534 are not 34
        (1234, [3, 3], False),  # 1,234.5 is not 1,234
        (534, [1, 1], False),  # out of range even with slack? 1..3 → no 534
    ],
)
def test_value_in_cited_lines(value, lines, expected):
    assert value_in_cited_lines(value, DOC, lines) is expected


@pytest.mark.parametrize(
    ("value", "lines"),
    [
        (0, [3, 3]),
        ("n/a", [3, 3]),
        (5, None),
        (5, [9, 3]),
        (5, ["a", 2]),
        (None, [3, 3]),
    ],
)
def test_unverifiable_inputs_give_none(value, lines):
    assert value_in_cited_lines(value, DOC, lines) is None


# ── wired into the extraction pass ───────────────────────────────────────────

SAMPLE = (
    "CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS\n"  # 1
    "(In millions)\n"  # 2
    "Three Months Ended June 27, 2026\n"  # 3
    "Total net sales 94,036\n"  # 4
    "Net income 23,434\n"  # 5
    "\n\n\n\n\n"  # 6-10
    "Notes\n"  # 11
)


def _concept(_id, key, label):
    return {
        "_id": _id,
        "concept": key,
        "taxonomy_key": key,
        "label": label,
        "statement_type": "income",
        "dimension": False,
        "dimension_concept": False,
        "calculated": False,
    }


def _run(monkeypatch, evidence):
    import gotham.application.earnings.agents.extraction as extraction

    result = {
        "__currency__": "USD",
        "__scale__": "millions",
        "__company_name__": "Apple Inc.",
        "__evidence__": evidence,
        "__missing__": "",
        "__derived__": "",
        "[us-gaap:Revenues]": 94_036_000_000,
        "[us-gaap:NetIncomeLoss]": 23_434_000_000,
    }
    monkeypatch.setattr(extraction, "run_agent_loop", lambda **kw: dict(result))
    targets = [
        _concept("r", "us-gaap:Revenues", "Total net sales"),
        _concept("n", "us-gaap:NetIncomeLoss", "Net income"),
    ]
    state = {
        "ticker": "AAPL",
        "company_name": "Apple Inc.",
        "cik": "0000320193",
        "raw_text": SAMPLE,
        "document_map": [{"exhibit": "EX-99.1", "line_start": 1, "line_end": 11}],
        "detected_period": {
            "period_type": "quarterly",
            "period_end": "2026-06-27",
            "quarter": 3,
            "period_label": "Three Months Ended June 27, 2026",
            "fiscal_year": 2026,
        },
        "target_statements": ["income"],
        "target_concepts": targets,
        "recent_concept_ids": [],
        "calculated_concepts": [],
        "findings": [],
    }
    return extraction._run_extraction_pass(state, SAMPLE, targets)


def test_correct_citations_raise_no_finding(monkeypatch):
    out = _run(
        monkeypatch,
        {
            "[us-gaap:Revenues]": {"lines": [4, 4]},
            "[us-gaap:NetIncomeLoss]": {"lines": [5, 5]},
        },
    )
    meta = out["value_metadata_by_id"]
    assert (
        meta["r"]["evidence_verified"] is True
        and meta["n"]["evidence_verified"] is True
    )
    assert not [f for f in out["findings"] if f["type"] == "evidence_not_in_source"]


def test_a_value_not_in_its_cited_lines_is_flagged(monkeypatch):
    out = _run(
        monkeypatch,
        {
            "[us-gaap:Revenues]": {"lines": [4, 4]},
            "[us-gaap:NetIncomeLoss]": {"lines": [11, 11]},
        },
    )
    assert out["value_metadata_by_id"]["n"]["evidence_verified"] is False
    (finding,) = [f for f in out["findings"] if f["type"] == "evidence_not_in_source"]
    assert finding["severity"] == "medium"
    assert finding["evidence"]["labels"] == ["Net income"]
    assert "n" in out["concept_metrics"]  # flagged, not dropped
