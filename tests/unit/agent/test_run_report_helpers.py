"""Run-report formatting helpers (F2: coverage kept when get_normalize_db moved)."""

from __future__ import annotations

import math

import pytest

from gotham.application.reporting import run_report as rr


@pytest.mark.parametrize(
    ("q", "out"),
    [(None, None), (2, 2), ("q3", 3), (" 4 ", 4), ("FY", None)],
)
def test_quarter_to_int(q, out):
    assert rr._quarter_to_int(q) == out


def test_fmt_period():
    assert rr._fmt_period(None, 1) == "?"
    assert rr._fmt_period(2024, "Q2") == "FY2024 Q2"
    assert rr._fmt_period(2024, None) == "FY2024"


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        (None, None, True),
        (None, 1, False),
        (1, None, False),
        (math.nan, math.nan, True),
        (1.0, 1.0000000001, True),
        ("x", "x", True),
        ("x", "y", False),
    ],
)
def test_values_equal(a, b, same):
    assert rr._values_equal(a, b) is same


@pytest.mark.parametrize(
    ("v", "out"),
    [
        (None, "null"),
        (True, "True"),
        (5.0, "5"),
        (1234.5, "1,234.50"),
        (12345, "12,345"),
        (0.25, "0.25"),
        ("t", "t"),
    ],
)
def test_fmt_val(v, out):
    assert rr._fmt_val(v) == out


def test_clean_label_takes_the_first_line():
    assert rr._clean_label(None) == ""
    assert rr._clean_label("  Revenue\nmore") == "Revenue"
    assert len(rr._clean_label("x" * 200)) == 90


@pytest.mark.parametrize(
    ("doc", "out"),
    [
        ({"low": 1, "high": 2, "unit": "USD"}, "1–2 USD"),
        ({"midpoint": 3}, "3"),
        ({"value": 4, "currency": "EUR"}, "4 EUR"),
        ({"low": 5}, "5"),
        ({"high": 6}, "6"),
        ({"raw_text": "flat"}, "flat"),
        ({}, "n/a"),
    ],
)
def test_format_guidance_value(doc, out):
    assert rr._format_guidance_value(doc) == out
