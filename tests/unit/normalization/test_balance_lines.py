"""The opening balance line is told apart from the closing one (D-211)."""

from gotham.domain.statements.balance_lines import (
    beginning_label,
    is_period_start_role,
)


def test_the_period_start_role_marks_the_opening_line():
    assert is_period_start_role("http://www.xbrl.org/2003/role/periodStartLabel")
    assert not is_period_start_role("http://www.xbrl.org/2003/role/periodEndLabel")
    assert not is_period_start_role(None)


def test_the_opening_label_is_written_from_the_closing_label():
    assert (
        beginning_label("Cash and restricted cash - End of period")
        == "Cash and restricted cash - beginning of period"
    )
    assert beginning_label("Cash, end of year") == "Cash, beginning of period"
    assert beginning_label("Cash at beginning of period") == (
        "Cash at beginning of period"
    )
    assert beginning_label("Cash") == "Cash, beginning of period"
    assert beginning_label(None) == "Cash, beginning of period"
