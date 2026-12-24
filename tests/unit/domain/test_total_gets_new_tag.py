"""A total with a new tag keeps its row; its old tag is now a part of it (D-283)."""

import pytest

from gotham.domain.concepts.line_match import FiledLine, StoredLine, match_lines

YEAR_END = (2021, 4)
TOTAL = "us-gaap:MarketableSecuritiesCurrent"
PART = "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent"
NAME = "Marketable securities"


def _rows_of(label=NAME, part_of=TOTAL, repeated=31397e6, other_rows=()):
    filed = [
        FiledLine(
            PART, {YEAR_END: 31397e6}, "Marketable debt securities", False, TOTAL
        ),
        FiledLine(TOTAL, {YEAR_END: repeated}, label),
    ]
    filed[0] = FiledLine(**{**filed[0].__dict__, "part_of": part_of})
    stored = StoredLine("old", PART, {YEAR_END: 31397e6}, (TOTAL,), NAME)
    found = match_lines(filed, [stored, *other_rows])
    return found[TOTAL].row_id, found[PART].row_id


def test_the_row_goes_with_the_total():
    assert _rows_of() == ("old", None)


@pytest.mark.parametrize(
    "given",
    [{"label": "Securities"}, {"part_of": None}, {"repeated": 40000e6}],
    ids=["another name", "not proven a part", "another figure"],
)
def test_otherwise_the_row_stays_with_its_tag(given):
    assert _rows_of(**given)[1] == "old"


def test_once_both_have_a_row_each_keeps_its_own():
    total = StoredLine("total", TOTAL, {YEAR_END: 31397e6}, (PART,), NAME)
    assert _rows_of(other_rows=[total]) == ("total", "old")
