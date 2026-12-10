"""Note lines that make up a balance sheet line (D-204), on made-up numbers."""

from __future__ import annotations

from gotham.domain.statements.components import (
    is_schedule_concept,
    reconcile_at_dates,
    reconcile_components,
)

D1, D0 = "2026-09-30", "2025-12-31"


def test_ppe_net_is_gross_less_accumulated_depreciation():
    got = reconcile_at_dates(
        {D1: 5_605.0, D0: 5_119.0},
        {
            "us-gaap:PropertyPlantAndEquipmentGross": {D1: 9_562.0, D0: 8_458.0},
            "us-gaap:AccumulatedDepreciation": {D1: 3_957.0, D0: 3_339.0},
        },
    )
    assert sorted(got or []) == [
        ("us-gaap:AccumulatedDepreciation", -1),
        ("us-gaap:PropertyPlantAndEquipmentGross", 1),
    ]


def test_parts_that_only_add_up_at_one_date_are_rejected():
    assert (
        reconcile_at_dates(
            {D1: 100.0, D0: 90.0},
            {"a:X": {D1: 60.0, D0: 50.0}, "a:Y": {D1: 40.0, D0: 30.0}},
        )
        is None
    )


def test_a_maturity_schedule_is_never_taken_as_parts():
    assert is_schedule_concept(
        "us-gaap:LesseeOperatingLeaseLiabilityPaymentsDueNextTwelveMonths"
    )
    assert is_schedule_concept(
        "us-gaap:FiniteLivedIntangibleAssetsAmortizationExpenseYearTwo"
    )
    assert not is_schedule_concept("us-gaap:InventoryFinishedGoodsNetOfReserves")
    got = reconcile_at_dates(
        {D1: 100.0},
        {
            "us-gaap:LesseeOperatingLeaseLiabilityPaymentsDueNextTwelveMonths": {
                D1: 70.0
            },
            "us-gaap:LesseeOperatingLeaseLiabilityPaymentsDueYearTwo": {D1: 30.0},
        },
    )
    assert got is None


def test_a_single_line_beside_the_total_is_not_a_breakdown():
    assert reconcile_components(100.0, [("a:Only", 100.0)]) is None
