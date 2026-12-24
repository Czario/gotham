"""A new tag that repeats the figure of a line gone from the filing is that line (D-277)."""

import pytest

from gotham.domain.concepts.line_match import FiledLine, StoredLine, match_lines

YEAR_END = (2019, 4)
TRADE, OTHER = (
    "us-gaap:AccountsPayableTradeCurrent",
    "us-gaap:AccountsPayableAndOtherAccruedLiabilitiesCurrent",
)
GROUP = "us-gaap:LiabilitiesCurrent"


def _match(filed_value=886e6, stored_value=886e6, parent=GROUP, extra=()):
    lines = [FiledLine(OTHER, {YEAR_END: filed_value}, "Other", parent=parent), *extra]
    rows = [StoredLine("r", TRADE, {YEAR_END: stored_value}, (), "Partners", GROUP)]
    return match_lines(lines, rows)[OTHER].row_id


def test_it_takes_the_row_of_the_line_that_is_gone():
    assert _match() == "r"


@pytest.mark.parametrize(
    "given",
    [
        {"filed_value": 885e6},
        {"parent": "us-gaap:LiabilitiesNoncurrent"},
        {"filed_value": 80e6, "stored_value": 80e6},
        {"extra": [FiledLine(TRADE, {YEAR_END: 900e6}, "Trade", parent=GROUP)]},
    ],
    ids=["other figure", "other group", "round figure", "line still filed"],
)
def test_otherwise_it_is_a_new_row(given):
    assert _match(**given) is None
