"""Pin small pure helpers that only ran indirectly (or not at all) in the suite.

Covers period matching/validation (domain/periods/fiscal.py), the restatement
evidence matchers (restatements/evidence.py), the normalization service's
period-key parser, and EDGAR's form-type lookup. CURRENT behavior, right or wrong.
"""

from __future__ import annotations

import re
from datetime import datetime as D

import pytest

from gotham.application.normalization.restatements import evidence as ev
from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.periods.fiscal import PeriodMatcher, PeriodParser
from gotham.infrastructure.sec import edgar

# ── domain/periods/fiscal.py ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "out"),
    [
        ("2025-03-29 (Q1)", D(2025, 3, 29)),
        ("2025-13-40", None),  # matches the pattern, not a date
        ("", None),
        ("Q1", None),
    ],
)
def test_extract_date_from_period_name(name, out):
    assert PeriodParser.extract_date_from_period_name(name) == out


@pytest.mark.parametrize(
    ("form", "months", "target", "end", "out"),
    [
        ("10-Q", 3.1, 3, D(2024, 3, 30), True),
        ("10-Q", 6, 3, D(2024, 3, 30), False),
        (None, 12, 12, D(2024, 3, 30), True),
        ("10-K", 9, 12, D(2024, 3, 30), False),
        (None, 3, 3, D(2024, 5, 30), False),  # end date too far off
    ],
)
def test_is_period_match(form, months, target, end, out):
    got = PeriodMatcher.is_period_match(
        D(2024, 1, 1), D(2024, 3, 31), end, months, target, form
    )
    assert got is out


@pytest.mark.parametrize(
    ("period", "form", "out"),
    [
        ("", "10-Q", (False, "No period selected")),
        ("2024-03-31 (Q1)", "10-Q", (True, "Period selection is appropriate")),
        (
            "2024-06-30 (6M YTD)",
            "10-Q",
            (
                False,
                "STRICT REJECTION: Period ending 2024-06-30 for quarterly filing"
                " - MUST use exactly 3-month period",
            ),
        ),
        (
            "2024-06-30 (Q2)",
            "10-K",
            (
                False,
                "WARNING: Selected quarterly period for annual filing"
                " - should use 12-month period",
            ),
        ),
        ("2024-12-31 (FY)", "10-K", (True, "Period selection is appropriate")),
        ("x", "8-K", (True, "Period selection is appropriate")),
    ],
)
def test_validate_period_selection(period, form, out):
    assert PeriodMatcher.validate_period_selection(period, form) == out


def test_log_strict_rejection_prints_the_verdict(capsys):
    PeriodMatcher.log_strict_rejection(5.0, "p", "10-Q", "why")
    PeriodMatcher.log_strict_rejection(3.0, "p", "10-Q")
    out = capsys.readouterr().out
    assert "Deviation: 2.000 months" in out
    assert "Reason: why" in out
    assert out.count("Reason:") == 1
    assert "Status: 🚫 Rejected" in out
    assert "Status: ✅ Would accept" in out


# ── restatements/evidence.py ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "out"),
    [
        (None, []),
        ("x", []),
        (0, ["0"]),
        (1234567, ["1,234,567", "1,234.6", "1.2"]),
        (1500000.0, ["1,500,000", "1,500", "1.5"]),
        (-2.5e9, ["2,500,000,000", "2,500,000", "2,500", "2.5"]),
    ],
)
def test_format_candidate_displays(value, out):
    assert ev._format_candidate_displays(value) == out


def test_find_matching_line():
    rx = re.compile("restated")
    lines = [
        "short",
        "Indicate by check mark whether the registrant restated",
        "The Company restated prior period amounts.",
        "Next line here",
    ]
    assert (
        ev._find_matching_line(lines, rx)
        == "The Company restated prior period amounts. — Next line here"
    )
    long = ev._find_matching_line(["x" * 300 + " restated " + "y" * 300], rx)
    assert long == "…" + "x" * 79 + " restated " + "y" * 219 + "…"
    assert ev._find_matching_line(["nothing to see here at all"], rx) is None


def test_find_matching_adjustment_table():
    table = {
        "title": "Revision",
        "rows": [
            ["", "As Previously Reported", "As Revised"],
            ["Revenue", "1,234", "1,250"],
        ],
    }
    assert ev._find_matching_adjustment_table([table], 1234e6, 1250e6) == {
        "matched_exact_row": "yes",
        "kind": "revision",
        "snippet": "Revision: Revenue | 1,234 | 1,250",
    }
    restated = {"rows": [["As previously reported", "As Restated"], ["Cost", "9", "8"]]}
    assert ev._find_matching_adjustment_table([restated], 1.0, 2.0) == {
        "matched_exact_row": "no",
        "kind": "restatement",
        "snippet": "Adjustment table found (As previously reported As Restated Cost 9 8)",
    }
    unrelated = [{"rows": [["a"]]}, {"rows": [["x", "y"], ["1", "2"]]}]
    assert ev._find_matching_adjustment_table(unrelated, 1.0, 2.0) is None


# ── normalization/service.py ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "out"),
    [
        ("2024-03-31", (2024, 1)),
        ("2024-06-30 (Q2)", (2024, 2)),
        ("2024-09-28", (2024, 3)),
        ("2024-12-31", (2024, 4)),
        ("2024 FY", (2024, None)),
        ("FY", (None, None)),
    ],
)
def test_parse_period_key(key, out):
    service = FinancialNormalizationService.__new__(FinancialNormalizationService)
    assert service._parse_period_key(key) == out


# ── infrastructure/sec/edgar.py ─────────────────────────────────────────────


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self._data


def test_get_filing_form_type(monkeypatch):
    calls = []
    data = {"filings": {"recent": {"form": ["10-K"], "accessionNumber": ["a1", "a2"]}}}

    def fake_get(url, **kw):
        calls.append(url)
        return _Resp(data)

    monkeypatch.setattr(edgar, "_edgar_get", fake_get)
    assert edgar.get_filing_form_type("320193", "a1") == "10-K"
    assert edgar.get_filing_form_type("320193", "a2") is None  # no form at index
    assert edgar.get_filing_form_type("320193", "zz") is None
    assert edgar.get_filing_form_type("", "a1") is None
    assert calls[0] == "https://data.sec.gov/submissions/CIK0000320193.json"
    monkeypatch.setattr(edgar, "_edgar_get", lambda url, **kw: _Resp({}, 503))
    assert edgar.get_filing_form_type("320193", "a1") is None
