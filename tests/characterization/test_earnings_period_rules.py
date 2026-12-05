"""Pin how the period agent's answer is parsed and gated (agent/period.py).

`_parse_period_result` turns the agent's finalize JSON into a typed dict (or
None); `apply_period_business_rules` applies Q4 == annual and the quarter rule.
They had no direct test. These pin CURRENT behavior, right or wrong.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from gotham.application.earnings.agents.period import (
    _parse_period_end,
    _parse_period_result,
    apply_period_business_rules,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (date(2026, 6, 30), date(2026, 6, 30)),
        ("2026-06-30", date(2026, 6, 30)),
        (" 6/30/2026 ", date(2026, 6, 30)),
        ("13/45/2026", None),  # slash form, impossible date
        ("June 30, 2026", date(2026, 6, 30)),
        ("Jun 30 2026", date(2026, 6, 30)),
        ("", None),
        ("   ", None),
        ("soon", None),
        (20260630, None),
        (None, None),
    ],
)
def test_parse_period_end(raw, expected):
    assert _parse_period_end(raw) == expected


def _answer(**fields):
    base = {
        "period_type": "quarterly",
        "period_end": "2026-06-30",
        "quarter": 2,
        "fiscal_year": 2026,
        "period_label": "Three Months Ended June 30, 2026",
    }
    base.update(fields)
    return json.dumps(base)


def test_parse_valid_answer():
    assert _parse_period_result(_answer()) == {
        "period_type": "quarterly",
        "period_end": date(2026, 6, 30),
        "quarter": 2,
        "fiscal_year": 2026,
        "period_label": "Three Months Ended June 30, 2026",
    }


def test_parse_strips_code_fences_and_surrounding_prose():
    fenced = "```json\n" + _answer() + "\n```"
    prose = "Here is the period: " + _answer() + " (done)"
    assert _parse_period_result(fenced)["quarter"] == 2
    assert _parse_period_result(prose)["quarter"] == 2


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"period_type": " Annual ", "quarter": None}, ("annual", None, 2026)),
        ({"quarter": "3"}, ("quarterly", 3, 2026)),
        ({"quarter": 4}, ("quarterly", 4, 2026)),  # Q4 is coerced later
        ({"fiscal_year": " 2026 "}, ("quarterly", 2, 2026)),
    ],
)
def test_parse_normalizes_fields(fields, expected):
    out = _parse_period_result(_answer(**fields))
    assert (out["period_type"], out["quarter"], out["fiscal_year"]) == expected


def test_parse_blank_label_becomes_none():
    assert _parse_period_result(_answer(period_label="  "))["period_label"] is None


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[1, 2]",
        _answer(period_type="monthly"),
        _answer(period_end="someday"),
        _answer(quarter="two"),
        _answer(quarter=5),
        _answer(fiscal_year=True),
        _answer(fiscal_year="FY26"),
        _answer(fiscal_year=0),
        _answer(fiscal_year=None),
    ],
)
def test_parse_rejects_unusable_answers(bad):
    assert _parse_period_result(bad) is None


def _parsed(**fields):
    base = {
        "period_type": "quarterly",
        "period_end": date(2026, 6, 30),
        "quarter": 2,
        "fiscal_year": 2026,
        "period_label": "Three Months Ended June 30, 2026",
    }
    base.update(fields)
    return base


def test_rules_keep_a_valid_quarter():
    assert apply_period_business_rules(_parsed()) == (_parsed(), None)


@pytest.mark.parametrize(
    "fields",
    [
        {"quarter": 4},
        {"quarter": None, "period_label": "Fourth Quarter ended June 30, 2026"},
    ],
)
def test_rules_coerce_q4_to_annual(fields):
    out, err = apply_period_business_rules(_parsed(**fields))
    assert err is None
    assert (out["period_type"], out["quarter"]) == ("annual", None)


def test_rules_drop_the_quarter_of_an_annual_period():
    out, err = apply_period_business_rules(_parsed(period_type="annual", quarter=3))
    assert err is None and out["quarter"] is None


@pytest.mark.parametrize(
    ("fields", "label"),
    [
        ({}, "Three Months Ended June 30, 2026"),  # parseable: kept
        ({"period_label": "Q2 2026-06-30"}, "Q2 2026-06-30"),  # ISO date: kept
        (
            {"period_label": "Three months ended 6/30/2026"},
            "Three Months Ended June 30, 2026",
        ),
        (
            {"period_type": "annual", "quarter": None, "period_label": "FY 2026"},
            "Fiscal Year Ended June 30, 2026",
        ),
        ({"period_label": None}, None),
    ],
)
def test_rules_make_the_label_carry_a_parseable_date(fields, label):
    out, err = apply_period_business_rules(_parsed(**fields))
    assert err is None and out["period_label"] == label


def test_rules_reject_a_quarter_without_a_number():
    assert apply_period_business_rules(_parsed(quarter=None)) == (
        None,
        "period_type=quarterly but quarter is null",
    )
