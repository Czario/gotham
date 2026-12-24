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


OTHER = {D1: 587.0, D0: 632.0}
NOTE = {
    "x:Taxes": {D1: 469.0, D0: 559.0},
    "x:DeferredRevenue": {D1: 40.0, D0: 15.0},
    "x:DeferredTax": {D1: 23.0, D0: 18.0},
    "x:Compensation": {D1: 19.0, D0: 12.0},
    "x:Rent": {D1: 17.0, D0: 9.0},
    "x:Other": {D1: 19.0, D0: 19.0},
    # a detail of the taxes, given for one date only
    "x:UnrecognizedBenefit": {D1: 116.0},
}


def test_a_set_that_more_dates_confirm_beats_a_smaller_one_by_chance():
    """D-340: 469 + 19 - 17 + 116 is 587 too, but nothing shows it at the other date."""
    got = reconcile_at_dates(OTHER, NOTE)
    assert dict(got or []) == {k: 1 for k in NOTE if k != "x:UnrecognizedBenefit"}


def test_the_full_table_with_a_line_that_is_zero_now_beats_a_set_by_chance():
    """D-340 with D-270: the rent ended, only the earlier date shows that it belongs."""
    note = {**NOTE, "x:Rent": {D1: 0.0, D0: 9.0}, "x:Other": {D1: 36.0, D0: 19.0}}
    note["x:UnrecognizedBenefit"] = {D1: 135.0}  # 469 + 23 - 40 + 135
    got = reconcile_at_dates(OTHER, note)
    assert dict(got or []) == {k: 1 for k in note if k != "x:UnrecognizedBenefit"}


TAXES = {"x:Unrecognized": {D1: 159.0}, "x:Interest": {D1: 25.0}}


def test_a_line_declared_with_a_period_fills_the_gap_it_leaves():
    """D-340: the filer declared its own tag for a balance with a period."""
    late = frozenset({"x:TransitionTax"})
    note = {**TAXES, "x:TransitionTax": {D1: 317.0}}
    got = reconcile_at_dates({D1: 501.0, D0: 513.0}, note, late=late)
    assert dict(got or []) == dict.fromkeys(note, 1)


def test_a_line_declared_with_a_period_is_not_used_without_need():
    late = frozenset({"x:Change"})
    note = {**TAXES, "x:Change": {D1: 134.0}}
    got = reconcile_at_dates({D1: 184.0}, note, late=late)
    assert dict(got or []) == dict.fromkeys(TAXES, 1)
    # neither taken off, nor with one other line only (a balance and its change)
    assert reconcile_at_dates({D1: 50.0}, note, late=late) is None
    assert reconcile_at_dates({D1: 293.0}, note, late=late) is None
