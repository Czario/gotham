"""Which quarters an annual figure is less, for its Q4 (D-257)."""

from gotham.domain.statements.quarter_rows import (
    AnnualLine,
    Pairing,
    QuarterRow,
    group_changed,
    pair_quarters,
)


def _row(tag, quarters=(1, 2, 3), label=""):
    return QuarterRow(dict.fromkeys(quarters, tag), label)


def test_the_linked_row_with_the_same_tag():
    assert pair_quarters({"a": AnnualLine("x:Rev", "q")}, {"q": _row("x:Rev")}) == {
        "a": Pairing("q", {1: "q", 2: "q", 3: "q"})
    }


def test_a_total_and_its_part_linked_the_wrong_way_round():
    annual = {
        "total": AnnualLine("us-gaap:NonoperatingIncomeExpense", "stray"),
        "part": AnnualLine("us-gaap:OtherNonoperatingIncomeExpense", "q"),
    }
    rows = {"q": _row("us-gaap:NonoperatingIncomeExpense"), "stray": _row("", ())}
    assert pair_quarters(annual, rows) == {
        "total": Pairing("q", {1: "q", 2: "q", 3: "q"})
    }


def test_quarters_split_over_two_rows_are_put_together():
    annual = {"a": AnnualLine("x:Deferred", "late")}
    rows = {"late": _row("x:Deferred", (1,)), "main": _row("x:Deferred", (2, 3))}
    assert pair_quarters(annual, rows) == {
        "a": Pairing("main", {1: "late", 2: "main", 3: "main"})
    }


def test_a_renamed_line_keeps_its_linked_row():
    annual = {"a": AnnualLine("x:New", "q"), "b": AnnualLine("x:Other", "r")}
    rows = {"q": _row("x:Old"), "r": _row("x:Other")}
    assert pair_quarters(annual, rows)["a"].row == "q"


def test_a_line_no_quarter_reported_stays_with_its_row():
    assert pair_quarters({"a": AnnualLine("x:Rare", "q")}, {"q": _row("", ())}) == {
        "a": Pairing("q")
    }


def test_the_same_label_finds_quarters_under_an_older_tag():
    annual = {"a": AnnualLine("x:FinanceLease", "empty", "principal payments")}
    rows = {
        "empty": _row("", ()),
        "old": _row("x:CapitalLease", label="principal payments"),
    }
    assert pair_quarters(annual, rows)["a"].row == "old"


def test_two_rows_with_the_tag_give_no_q4():
    annual = {"a": AnnualLine("x:Tax", None)}
    assert pair_quarters(annual, {"p": _row("x:Tax"), "q": _row("x:Tax")}) == {}


def test_a_region_that_would_shrink_was_redefined():
    quarters = {"row": {1: 2_800.0, 2: 3_300.0, 3: 3_700.0}, "us": {1: 2_500.0}}
    assert group_changed({"row": 2_377.0, "us": 12_000.0}, quarters)
    assert not group_changed({"row": 13_900.0, "us": 12_000.0}, quarters)


def test_a_breakdown_with_losses_may_shrink():
    quarters = {"labs": {1: 5.0, 2: 5.0, 3: 5.0}, "apps": {1: -9.0}}
    assert not group_changed({"labs": 10.0, "apps": 4.0}, quarters)


def test_a_tag_used_once_for_a_smaller_line_does_not_give_that_quarter():
    """D-264: Q1 filed "other expense" under the tag of the total; the total of Q1 came
    with a later filing in the row that holds the total of the other quarters."""
    tag = "us-gaap:NonoperatingIncomeExpense"
    annual = {"year": AnnualLine(tag, "small line")}
    rows = {
        "small line": QuarterRow({1: tag}),
        "total": QuarterRow({1: tag, 2: tag, 3: tag}),
    }

    pairing = pair_quarters(annual, rows)["year"]

    assert pairing == Pairing("total", {1: "total", 2: "total", 3: "total"})


def test_the_printed_label_wins_over_a_tag_used_for_another_line():
    """D-322: the 10-Qs give "Other long-term" the tag the 10-K gives "Accrued"."""
    annual = {
        "accrued": AnnualLine("AccruedAndOther", "qa", "accrued"),
        "other": AnnualLine("OtherNoncurrent", "qo", "other long-term"),
    }
    rows = {
        "qa": QuarterRow(
            dict.fromkeys((1, 2, 3), "Accrued"),
            "accrued",
            dict.fromkeys((1, 2, 3), "accrued"),
        ),
        "qo": QuarterRow(
            dict.fromkeys((1, 2, 3), "AccruedAndOther"),
            "other long-term",
            dict.fromkeys((1, 2, 3), "other long-term"),
        ),
    }
    pairs = pair_quarters(annual, rows)
    assert {k: p.row for k, p in pairs.items()} == {"accrued": "qa", "other": "qo"}
    assert all(set(p.sources) == {1, 2, 3} for p in pairs.values())
