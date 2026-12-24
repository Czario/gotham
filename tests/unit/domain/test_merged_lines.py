"""Lines a later filing merged into another one (D-255)."""

from gotham.domain.statements.merged_lines import (
    adds_up,
    merged_away,
    turned_in_column,
)

M = 1e6
OLD = {"payable": 4_083 * M, "accrued": 14_312 * M, "deposits": 561 * M}


def test_a_line_folded_into_another_is_named():
    after = {**OLD, "accrued": 14_873 * M}
    total = 18_956 * M
    shown = {"payable", "accrued"}
    assert merged_away(total, total, OLD, after, shown) == {"deposits"}


def test_two_lines_folded_into_a_new_one():
    before = {"a": 5 * M, "b": 7 * M, "c": 20 * M}
    after = {**before, "ab": 12 * M}
    assert merged_away(32 * M, 32 * M, before, after, {"ab", "c"}) == {"a", "b"}


def test_a_line_that_is_only_missing_from_the_filing_stays():
    total = 18_956 * M
    assert merged_away(total, total, OLD, OLD, {"payable", "accrued"}) == set()


def test_a_memo_line_outside_the_sum_stays():
    before = {**OLD, "memo": 90 * M}
    after = {**before, "accrued": 14_873 * M}
    total = 18_956 * M
    assert merged_away(total, total, before, after, {"payable", "accrued"}) == set()


def test_a_section_without_a_total_is_left_alone():
    after = {**OLD, "accrued": 14_873 * M}
    assert merged_away(None, None, OLD, after, {"payable", "accrued"}) == set()


def test_the_total_was_restated_by_another_filing_before_the_lines():
    """D-291: the 10-K restated the quarter's total, the 10-Q a year later its lines."""
    before = {"leases": -312 * M, "benefit": 494 * M, "other": 2 * M}
    shown = {"leases", "other"}
    now = -310 * M
    assert merged_away(now, now, before, before, shown) == set()
    found = merged_away(now, now, before, before, shown, earlier_totals=[184 * M, now])
    assert found == {"benefit"}


def test_a_line_and_its_counter_entry_go_together():
    before = {"income": 100 * M, "benefit": 49 * M, "excess": -49 * M, "other": 5 * M}
    total = 105 * M
    assert merged_away(total, total, before, before, {"income", "other"}) == {
        "benefit",
        "excess",
    }
    zero = {**before, "excess": 0.0, "benefit": 0.0}
    assert merged_away(total, total, zero, zero, {"income", "other"}) == set()


def test_a_line_and_its_counter_entry_go_also_when_half_the_lines_were_restated():
    """D-306: the 10-K had restated net income and the total, the 10-Q the rest."""
    before = {"income": 1738 * M, "other": 1245 * M, "in": 494 * M, "out": -494 * M}
    after = {**before, "other": 1739 * M}
    shown = {"income", "other"}
    gone = merged_away(3477 * M, 3477 * M, before, after, shown, [2755 * M])
    assert gone == {"in", "out"}
    # two lines that do not cancel need the proof from before
    after = {**before, "other": 1739 * M, "out": -400 * M}
    assert merged_away(3477 * M, 3477 * M, before, after, shown) == set()


def test_figures_in_thousands_and_in_millions_add_up_but_for_rounding():
    """D-309: the total and two lines were restated in millions, the others not."""
    lines = [4_100_000, 36_750_000, -48e6, 33e6, 1_477_500_000]
    assert adds_up(1504e6, lines)
    assert not adds_up(1506e6, lines)
    # one round figure among thousands is chance
    assert not adds_up(1504e6, [4_100_000, 1_499_100_000])


def test_a_total_in_millions_over_exact_lines():
    lines = [488_900_000, 14_100_000, 1_384_300_000]
    assert adds_up(1887e6, lines)
    assert not adds_up(1888e6, lines)


def test_a_calculated_quarter_is_as_exact_as_the_year_it_comes_from():
    lines = [1_369_500_000, -48_300_000, -37_300_000, 3_400_000]
    assert not adds_up(1_288_400_000, lines)
    assert adds_up(1_288_400_000, lines, [69e6, -5e6, 1_477_500_000])


#: a 10-Q of the year after, which dropped the tax benefit under a new accounting rule
SECTION = {"income": 208 * M, "costs": 126 * M, "other": 4 * M, "tax": -9 * M}
GIVEN = {"income": 208 * M, "costs": 126 * M, "other": -4 * M}


def test_a_line_given_with_the_other_sign_is_turned_when_its_filing_proves_it():
    assert turned_in_column(330 * M, SECTION, GIVEN) == "other"
    # as printed before, the lines are the total: only another way of printing
    assert turned_in_column(338 * M, SECTION, GIVEN) is None
    assert turned_in_column(329 * M, SECTION, GIVEN) is None


def test_the_lines_of_a_filing_that_are_the_total_need_no_proof_from_before():
    before = {**SECTION, "income": 196 * M}
    after = {**SECTION, "other": -4 * M}
    shown = set(GIVEN)
    total = 330 * M
    assert merged_away(total, total, before, after, shown) == set()
    assert merged_away(total, total, before, after, shown, column=shown) == {"tax"}
    # to the last digit
    off = 331 * M
    assert merged_away(off, off, before, after, shown, column=shown) == set()
