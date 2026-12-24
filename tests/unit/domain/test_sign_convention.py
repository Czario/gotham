"""One sign convention per income statement line (D-218), on made-up numbers."""

from gotham.domain.statements.sign_convention import (
    aligned_fields,
    as_printed,
    in_stored_sign,
    is_reversed,
    mark_for_value,
    printed_sign_stands,
    values_to_flip,
)


def _doc(value, day, reversed_=None, **more):
    sign = {"fact_id": day, "concept": more.pop("tag", "x:Tax")}
    if reversed_ is not None:
        sign["reversed"] = reversed_
    return {
        "value": value,
        "sec_html_sign": sign,
        "reporting_period": {"period_date": day},
        **more,
    }


def test_the_newest_filing_sets_the_convention():
    old = _doc(-50.0, "2012-06-30", True)
    new = _doc(60.0, "2025-06-30", False)
    assert values_to_flip([old, new]) == [old]
    assert aligned_fields(old)["value"] == 50.0


def test_a_real_benefit_is_left_alone():
    benefit = _doc(-5.0, "2024-03-31", False)
    assert values_to_flip([benefit, _doc(60.0, "2025-06-30", False)]) == []


def test_unknown_calculated_and_other_tag_values_are_never_changed():
    new = _doc(60.0, "2025-06-30", False)
    legacy = _doc(-50.0, "2012-06-30")
    derived = _doc(-50.0, "2012-12-31", True, calculated=True)
    other_tag = _doc(-50.0, "2012-03-31", True, tag="x:Other")
    assert values_to_flip([legacy, derived, other_tag, new]) == []


def test_aligning_twice_changes_nothing_and_can_be_undone():
    old = _doc(
        -50.0,
        "2012-06-30",
        True,
        as_reported={"value": -50.0},
        revisions=[{"value": -50.0}],
        revised_info={"previous_value": -48.0, "delta": -2.0},
    )
    new = _doc(60.0, "2025-06-30", False)
    aligned = {**old, **aligned_fields(old)}
    assert aligned["as_reported"]["value"] == 50.0
    assert aligned["revisions"][0]["value"] == 50.0
    assert aligned["revised_info"] == {"previous_value": 48.0, "delta": 2.0}
    assert values_to_flip([aligned, new]) == []
    undone = as_printed(aligned)
    assert undone["value"] == -50.0 and undone["as_reported"]["value"] == -50.0
    assert is_reversed(undone) is True


def test_an_unverified_value_says_it_through_its_negated_label():
    marker = {"status": "unverified", "sign_from": "xbrl_negated_label"}
    assert is_reversed({"value": -1.0, "sec_verification": marker}) is True
    assert (
        is_reversed({"value": 1.0, "sec_verification": {"status": "unverified"}})
        is False
    )


def test_a_comparative_that_keeps_the_stored_sign_says_so():
    mark = {"fact_id": "f", "reversed": False}
    kept = {"value": -60.0, "sec_html_sign": mark_for_value(mark, 60.0, -60.0)}
    assert is_reversed(kept) is True
    assert mark_for_value(mark, 60.0, 60.0) == mark


def test_a_cash_flow_sign_read_from_the_page_is_never_turned():
    """D-321: "other" is printed 1,572 in both filings; the filer turned its XBRL."""
    page = {"sign_info": {"sign_from": "filing_page", "reversed": True}}
    label = {"sign_info": {"sign_from": "xbrl_negated_label"}}
    assert printed_sign_stands("cashflow", page)
    assert printed_sign_stands("cashflow", {"sec_html_sign": {"reversed": True}})
    assert not printed_sign_stands("cashflow", label)
    assert not printed_sign_stands("income", page)
    # an income statement line still follows its stored convention
    stored = {"value": 887.0, "sec_html_sign": {"reversed": False}}
    assert in_stored_sign(stored, page, 1572.0) == -1572.0
