"""The tag, label and unit a filing used for one figure (D-237)."""

import pytest

from gotham.domain.statements.reported import measure, reported_fields


@pytest.mark.parametrize(
    ("unit", "expected"),
    [
        ("USD", {"unit": "currency", "currency": "USD"}),
        ("usd", {"unit": "currency", "currency": "USD"}),
        ("iso4217_EUR", {"unit": "currency", "currency": "EUR"}),
        ("U_iso4217USD", {"unit": "currency", "currency": "USD"}),
        ("U_iso4217USD_xbrlishares", {"unit": "per_share", "currency": "USD"}),
        ("usdPerShare", {"unit": "per_share", "currency": "USD"}),
        ("shares", {"unit": "shares"}),
        ("U_xbrlishares", {"unit": "shares"}),
        ("pure", {"unit": "pure"}),
        ("Unit1", {}),
        ("Unit_Standard_abc", {}),
        (None, {}),
    ],
)
def test_measure_reads_a_unit_id(unit, expected):
    assert measure(unit) == expected


def test_reported_fields_leave_out_what_is_not_known():
    assert reported_fields({"concept": "a:B", "label": None}) == {
        "reported_concept": "a:B"
    }
