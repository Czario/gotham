"""The one quarterly subtraction (C14, DUP-12, D-70).

``quarter_from_ytd`` must give bit-for-bit what each caller computed inline
before C14; the ``_OLD`` expressions below are verbatim copies of those lines
(normalization Q2/Q3, XBRL Q4 with its as-reported twin, earnings Q4, the
earnings de-accumulation tool), compared with ``repr`` so ``-0.0``, ``nan``
and ``inf`` count.
"""

from __future__ import annotations

import itertools
import math

import pytest

from gotham.domain.earnings.deaccumulate import q4_from_annual, quarter_from_ytd

VALUES = [
    0.0,
    -0.0,
    1.0,
    -1.0,
    0.1,
    0.2,
    0.3,
    1e16,
    -1e16,
    3,
    123456789.123456789,
    math.inf,
    -math.inf,
    math.nan,
    2.5e-7,
]


def _same(a, b):
    return repr(a) == repr(b) and type(a) is type(b)


def _old_norm_q2(raw_val, q1_val):
    return raw_val - q1_val


def _old_norm_q3(raw_val, q1, q2):
    prior_sum = q1 + q2
    return raw_val - prior_sum


def _old_xbrl_q4(a_val, q1, q2, q3):
    q_map = {1: q1, 2: q2, 3: q3}
    return round(float(a_val) - (q_map[1] + q_map[2] + q_map[3]), 6)


def _old_earnings_q4(annual_value, q1, q2, q3):
    return annual_value - (
        (q1 if q1 is not None else 0.0)
        + (q2 if q2 is not None else 0.0)
        + (q3 if q3 is not None else 0.0)
    )


def _old_tool(value, priors):
    prior_sum = sum(priors)
    return round(value - prior_sum, 6)


TRIPLES = list(itertools.product(VALUES[:9] + [math.nan, math.inf], repeat=3))


@pytest.mark.parametrize("raw", VALUES)
def test_normalization_q2_and_q3(raw):
    for q1, q2 in itertools.product(VALUES, repeat=2):
        assert _same(quarter_from_ytd(raw, [q1]), _old_norm_q2(raw, q1))
        assert _same(quarter_from_ytd(raw, [q1, q2]), _old_norm_q3(raw, q1, q2))


@pytest.mark.parametrize("annual", VALUES)
def test_q4_from_annual(annual):
    for q1, q2, q3 in TRIPLES:
        if not (math.isinf(annual) and math.isnan(q1)):  # round(nan/inf) raises in both
            try:
                old = _old_xbrl_q4(annual, q1, q2, q3)
            except (OverflowError, ValueError) as exc:
                with pytest.raises(type(exc)):
                    q4_from_annual(float(annual), q1, q2, q3, ndigits=6)
            else:
                assert _same(q4_from_annual(float(annual), q1, q2, q3, ndigits=6), old)
        assert _same(
            q4_from_annual(annual, q1, q2, q3), _old_earnings_q4(annual, q1, q2, q3)
        )


def test_earnings_q4_missing_quarters_count_as_zero():
    for q1, q2, q3 in [
        (None, 1.0, 2.0),
        (1.0, None, None),
        (None, None, None),
        (-0.0, None, -0.0),
    ]:
        for annual in (10.0, -0.0, 0.0, 7):
            new = q4_from_annual(
                annual,
                q1 if q1 is not None else 0.0,
                q2 if q2 is not None else 0.0,
                q3 if q3 is not None else 0.0,
            )
            assert _same(new, _old_earnings_q4(annual, q1, q2, q3))


@pytest.mark.parametrize("value", VALUES)
def test_tool_sum_from_zero(value):
    for n in (1, 2):
        for priors in itertools.product(VALUES, repeat=n):
            try:
                old = _old_tool(value, list(priors))
            except (OverflowError, ValueError) as exc:
                with pytest.raises(type(exc)):
                    quarter_from_ytd(value, list(priors), start=0, ndigits=6)
                continue
            assert _same(quarter_from_ytd(value, list(priors), start=0, ndigits=6), old)


def test_signed_zero_is_why_start_exists():
    # sum() starts at int 0, so an all -0.0 prior sums to 0.0; a plain fold keeps -0.0.
    assert repr(quarter_from_ytd(-0.0, [-0.0])) == "0.0"
    assert repr(quarter_from_ytd(-0.0, [-0.0], start=0)) == "-0.0"


def test_no_priors():
    assert quarter_from_ytd(5.0, []) == 5.0
    assert quarter_from_ytd(5.0, [], start=0) == 5.0
    assert quarter_from_ytd(5.123456789, [], ndigits=3) == 5.123
