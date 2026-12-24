"""Which stored row each line of a filing belongs to (D-236)."""

import pytest

from gotham.domain.concepts import line_match
from gotham.domain.concepts.line_match import (
    FiledLine,
    StoredLine,
    compare_figures,
    match_lines,
)


def _row(row_id, concept, figures, **extra):
    return StoredLine(row_id, concept, figures, **extra)


def _match(filed, stored):
    return {
        concept: (m.row_id, m.reason)
        for concept, m in match_lines(filed, stored).items()
    }


def test_the_figures_decide_when_a_tag_moves_to_another_line():
    """The old "accounts payable" row is now called trade payables, and the tag
    it had goes to a new, wider line. Looking the tag up alone swaps the two."""
    stored = [
        _row(
            "ap", "us-gaap:AccountsPayableCurrent", {2022: 50}, label="Accounts payable"
        )
    ]
    filed = [
        FiledLine(
            "us-gaap:AccountsPayableCurrent",
            {2022: 80, 2023: 90},
            label="Accounts payable and accrued",
        ),
        FiledLine(
            "us-gaap:AccountsPayableTradeCurrent",
            {2022: 50, 2023: 55},
            label="Trade accounts payable",
        ),
    ]

    assert _match(filed, stored) == {
        "us-gaap:AccountsPayableTradeCurrent": ("ap", "same_figures"),
        "us-gaap:AccountsPayableCurrent": (None, "new"),
    }


def test_two_lines_of_one_filing_never_share_a_row():
    stored = [
        _row("ap", "us-gaap:AccountsPayableCurrent", {1: 10}, label="Accounts payable"),
        _row("pp", "co:PartnersPayable", {1: 10}, label="Partners payable"),
    ]
    filed = [
        FiledLine("co:PartnersPayable", {1: 10, 2: 11}, label="Partners payable"),
        FiledLine(
            "us-gaap:AccountsPayableCurrent", {1: 10, 2: 12}, label="Accounts payable"
        ),
    ]

    assert _match(filed, stored) == {
        "co:PartnersPayable": ("pp", "same_tag_same_figures"),
        "us-gaap:AccountsPayableCurrent": ("ap", "same_tag_same_figures"),
    }


def test_a_renamed_tag_keeps_its_row_even_with_the_other_sign():
    stored = [_row("r", "us-gaap:OtherCost", {1: -7, 2: -9}, label="Other costs")]
    filed = [FiledLine("co:OtherCostNet", {1: 7, 2: 9, 3: 4}, label="Other costs, net")]

    assert _match(filed, stored) == {"co:OtherCostNet": ("r", "same_figures")}


def test_a_restated_line_keeps_its_row():
    stored = [_row("rev", "us-gaap:Revenues", {1: 100, 2: 110})]
    filed = [FiledLine("us-gaap:Revenues", {2: 108, 3: 120})]

    assert _match(filed, stored) == {"us-gaap:Revenues": ("rev", "restated")}


def test_a_standard_successor_tag_keeps_the_row_though_restated():
    stored = [_row("rev", "us-gaap:SalesRevenueNet", {1: 100})]
    filed = [
        FiledLine(
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            {1: 98, 2: 120},
        )
    ]

    assert list(_match(filed, stored).values()) == [("rev", "equivalent_tag")]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Earnings per share, basic", "Earnings per share, diluted"),
        ("Deferred taxes, current", "Deferred taxes, non-current"),
        ("Shares remaining for repurchase", "Shares authorized for repurchase"),
        ("Purchases of securities", "Sales of securities"),
    ],
)
def test_equal_figures_under_opposite_names_go_to_review(old, new):
    stored = [_row("r", "co:Old", {1: 5}, label=old)]

    match = match_lines([FiledLine("co:New", {1: 5}, label=new)], stored)["co:New"]

    assert (match.row_id, match.reason, match.review) == (None, "review", ("r",))


def test_equal_figures_that_fit_two_rows_go_to_review():
    stored = [
        _row("a", "co:InterestCost", {1: 5}, label="Interest cost"),
        _row("b", "co:InterestCostNet", {1: 5}, label="Interest cost, net"),
    ]

    match = match_lines(
        [FiledLine("co:InterestCharge", {1: 5}, label="Interest cost total")], stored
    )

    assert match["co:InterestCharge"].row_id is None
    assert set(match["co:InterestCharge"].review) == {"a", "b"}


def test_the_same_label_with_other_figures_is_another_line():
    stored = [_row("r", "co:Old", {1: 5}, label="Inventory")]

    match = match_lines([FiledLine("co:New", {1: 900}, label="Inventory")], stored)[
        "co:New"
    ]

    assert (match.row_id, match.reason) == (None, "review")


@pytest.mark.parametrize(
    ("line", "row_parent", "expected"),
    [
        (FiledLine("co:New", {2: 5}, label="Inventory (Note 4)"), None, "r"),
        (FiledLine("co:New", {2: 5}, label="Inventory", label_shared=True), None, None),
        (FiledLine("co:New", {2: 5}, label="Inventory", parent="co:B"), "co:A", None),
        (FiledLine("co:New", {2: 5}, label="Other"), None, None),
    ],
)
def test_a_label_decides_only_without_figures_and_only_when_it_is_clear(
    line, row_parent, expected
):
    label = "Other" if line.label == "Other" else "Inventory"
    stored = [_row("r", "co:Old", {1: 5}, label=label, parent=row_parent)]

    assert match_lines([line], stored)["co:New"].row_id == expected


def test_net_income_measures_are_never_one_line():
    stored = [_row("ni", "us-gaap:NetIncomeLoss", {1: 5}, label="Net income")]

    match = match_lines(
        [FiledLine("us-gaap:ProfitLoss", {1: 5}, label="Net income")], stored
    )

    assert match["us-gaap:ProfitLoss"].row_id is None


def test_a_new_prefix_is_the_same_tag():
    stored = [_row("r", "fb:RestOfWorld", {1: 5})]

    assert _match([FiledLine("meta:RestOfWorld", {1: 5})], stored) == {
        "meta:RestOfWorld": ("r", "same_tag_same_figures")
    }


def test_the_row_that_has_the_tag_now_comes_before_one_that_had_it_once():
    stored = [
        _row("old", "co:Trade", {}, aliases=("co:Payable",)),
        _row("now", "co:Payable", {}),
    ]

    assert _match([FiledLine("co:Payable", {9: 1})], stored) == {
        "co:Payable": ("now", "same_tag")
    }


def test_zeros_prove_nothing():
    assert compare_figures({1: 0, 2: 0}, {1: 0, 2: 0}) is None
    assert compare_figures({1: 0, 2: 3}, {1: 0, 2: 3}) is True
    assert compare_figures({1: 2, 2: 3}, {1: -2, 2: 3}) is False


def test_a_margin_is_not_the_money_its_old_name_mentions():
    assert line_match.tag_key("net-margin-us-gaap:NetIncomeLoss") != line_match.tag_key(
        "us-gaap:NetIncomeLoss"
    )
    assert line_match.tag_key("ifrs-full:Revenue") == line_match.tag_key("x:Revenue")


def test_incompatible_financial_concepts_never_auto_merge():
    # Debt proceeds vs common stock proceeds (PLTR case)
    assert line_match.are_incompatible_concepts(
        "us-gaap:ProceedsFromIssuanceOfCommonStock",
        "us-gaap:ProceedsFromDebtNetOfIssuanceCosts",
        "Proceeds from the issuance of common stock, net of issuance costs",
        "Proceeds from issuance of debt, net of issuance costs",
    )
    # Operating lease vs finance lease
    assert line_match.are_incompatible_concepts(
        "us-gaap:OperatingLeaseLiability", "us-gaap:FinanceLeaseLiability"
    )
    # Common stock vs preferred stock
    assert line_match.are_incompatible_concepts(
        "us-gaap:CommonStockValue", "us-gaap:PreferredStockValue"
    )
    # Realized vs unrealized gain/loss
    assert line_match.are_incompatible_concepts(
        "us-gaap:MarketableSecuritiesRealizedGainLoss",
        "us-gaap:MarketableSecuritiesUnrealizedGainLoss",
    )
    # Proceeds vs repayments
    assert line_match.are_incompatible_concepts(
        "us-gaap:ProceedsFromLongTermLinesOfCredit",
        "us-gaap:RepaymentsOfLongTermLinesOfCredit",
    )
    # Even with identical figures, debt and common stock must stay separate
    stored = [
        _row(
            "debt",
            "us-gaap:ProceedsFromDebtNetOfIssuanceCosts",
            {2020: 199.0},
            label="Proceeds from issuance of debt, net of issuance costs",
        )
    ]
    filed = [
        FiledLine(
            "us-gaap:ProceedsFromIssuanceOfCommonStock",
            {2020: 199.0},
            label="Proceeds from the issuance of common stock, net of issuance costs",
        )
    ]
    assert _match(filed, stored) == {
        "us-gaap:ProceedsFromIssuanceOfCommonStock": (None, "review")
    }
    # Legitimate renames remain compatible
    assert (
        line_match.are_incompatible_concepts(
            "us-gaap:Revenues",
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "Revenue",
            "Total revenue",
        )
        is None
    )


def test_a_tag_given_to_another_printed_line_does_not_take_the_row():
    """D-316: the 10-K's tag of "accrued" is that of "other long-term" in the 10-Q."""
    stored = [
        _row(
            "accrued", "x:AccruedAndOther", {1: -98}, label="Accrued and other current"
        ),
        _row("long", "x:OtherNoncurrent", {0: 10}, label="Other long-term"),
    ]
    filed = [
        FiledLine("x:AccruedAndOther", {1: -69, 2: -57}, label="Other long-term"),
        FiledLine("x:Accrued", {1: -29, 2: 58}, label="Accrued and other current"),
    ]
    assert _match(filed, stored) == {
        "x:Accrued": ("accrued", "same_label"),
        "x:AccruedAndOther": ("long", "same_label"),
    }
    # figures that repeat speak louder than the name
    same = [FiledLine("x:AccruedAndOther", {1: -98}, label="Other long-term"), filed[1]]
    assert _match(same, stored)["x:AccruedAndOther"][0] == "accrued"
