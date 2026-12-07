"""A synthetic subtotal is verified only from verified SEC HTML operands."""

from __future__ import annotations

import pytest

from gotham.infrastructure.verification.sec_html_gate import (
    _verify_derived_item_from_operands as verify_derived,
    strip_sec_cdn_telemetry,
)


def _operands():
    return {
        "Assets": ("us-gaap:Assets", 100.0),
        "AssetsCurrent": ("us-gaap:AssetsCurrent", 40.0),
    }


def test_matching_difference_is_verified_and_records_its_operands():
    item = {"value": 60.0000001}
    known = _operands()
    assert verify_derived(item, "us-gaap:AssetsNoncurrent", known) is True
    assert item["value"] == 60.0
    assert item["sec_html_sign"]["derived_from"] == [
        "us-gaap:Assets",
        "us-gaap:AssetsCurrent",
    ]
    assert known["AssetsNoncurrent"] == ("us-gaap:AssetsNoncurrent", 60.0)


def test_gross_profit_subtracts_the_magnitude_of_cost():
    known = {
        "Revenues": ("us-gaap:Revenues", 100.0),
        "CostOfRevenue": ("us-gaap:CostOfRevenue", -30.0),
    }
    assert verify_derived({"value": 70.0}, "us-gaap:GrossProfit", known) is True


@pytest.mark.parametrize(
    ("value", "concept", "known"),
    [
        (None, "us-gaap:AssetsNoncurrent", _operands()),
        (True, "us-gaap:AssetsNoncurrent", _operands()),
        (60.0, "us-gaap:SomethingElse", _operands()),  # no identity for it
        (60.0, "us-gaap:AssetsNoncurrent", {}),  # operands unverified
        (75.0, "us-gaap:AssetsNoncurrent", _operands()),  # does not add up
    ],
)
def test_anything_else_is_not_verified(value, concept, known):
    item = {"value": value}
    assert verify_derived(item, concept, known) is False
    assert "sec_html_sign" not in item


def test_stripping_cdn_telemetry_from_empty_html_is_a_no_op():
    assert strip_sec_cdn_telemetry("") == ""
