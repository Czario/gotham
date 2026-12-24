"""The place of a line is a question of the period (D-324), or of another line (D-325)."""

from gotham.domain.statements.line_places import lines_elsewhere, taken_over
from gotham.domain.statements.section_totals import Statement, missing_subtotals

PATHS = {"total": "1", "plant": "1.1", "other": "1.2", "part": "1.2.1", "rest": "1.2.2"}


def _given(statement, **dates):
    return {
        row: {p: dates.get(f"y{p}", f"{p}-12") for p in figures}
        for row, figures in statement.figures.items()
    }


def _grew_out_of_other(**changes):
    figures = {
        "total": {2021: 100, 2022: 110, 2023: 150, 2024: 190},
        "plant": {2021: 70, 2022: 75, 2023: 80, 2024: 90},
        "other": {2021: 30, 2022: 35, 2023: 30, 2024: 40},
        "part": {2021: 10, 2022: 12, 2023: 40, 2024: 60},
        "rest": {2021: 20, 2022: 23, 2023: 30, 2024: 40},
        **changes,
    }
    return Statement(PATHS, figures)


def test_a_part_that_became_a_line_moves_only_in_its_later_periods():
    statement = _grew_out_of_other()
    place = lines_elsewhere(statement, _given(statement))["part"]
    assert place == ("total", {2023, 2024}, False)


def test_the_filing_and_not_the_period_says_when_the_line_moved():
    # 2021 was given the new way by a 10-K that is newer than the filings of 2022 and 2023
    statement = _grew_out_of_other(
        total={2021: 100, 2022: 110, 2023: 150, 2024: 190},
        plant={2021: 70, 2022: 75, 2023: 110, 2024: 90},
        other={2021: 20, 2022: 35, 2023: 40, 2024: 40},
        part={2021: 10, 2022: 12, 2023: 10, 2024: 60},
    )
    assert lines_elsewhere(statement, _given(statement)) == {}
    given = _given(statement, y2021="2024-06")
    assert lines_elsewhere(statement, given)["part"].periods == {2021, 2024}


def test_one_period_or_a_line_that_moves_back_and_forth_proves_nothing():
    once = _grew_out_of_other(total={2021: 100, 2022: 110, 2023: 110, 2024: 190})
    assert lines_elsewhere(once, _given(once)) == {}
    mixed = _grew_out_of_other(
        total={2021: 110, 2022: 110, 2023: 110, 2024: 190},
    )
    assert lines_elsewhere(mixed, _given(mixed)) == {}


def test_a_line_beside_the_section_it_is_a_part_of_goes_under_it():
    paths = {"total": "1", "cash": "1.1", "prepaid": "1.2", "a": "1.2.1", "s": "1.3"}
    statement = Statement(
        paths,
        {
            "total": {2021: 100, 2022: 120},
            "cash": {2021: 60, 2022: 70},
            "prepaid": {2021: 40, 2022: 50},
            "a": {2021: 27, 2022: 38},
            "s": {2021: 13, 2022: 12},
        },
    )
    assert lines_elsewhere(statement, _given(statement)) == {
        "s": ("prepaid", {2021, 2022}, True)
    }
    # a later note gives the line a figure that its section has no place for
    for row, figure in {
        "total": 130,
        "cash": 80,
        "prepaid": 50,
        "a": 50,
        "s": 99,
    }.items():
        statement.figures[row][2023] = figure
    assert lines_elsewhere(statement, _given(statement)) == {}
    for figures in statement.figures.values():
        del figures[2023]
    # two totals have to say so: here the row beside adds up as it is
    statement.figures["a"] = {2021: 40, 2022: 50}
    assert lines_elsewhere(statement, _given(statement)) == {}


def test_a_new_figure_in_the_wrong_one_of_two_places_needs_its_own_proof_only():
    paths = {**PATHS, "beside": "1.3"}
    figures = _grew_out_of_other().figures
    figures["beside"] = {2023: figures["part"].pop(2023)}
    statement = Statement(paths, figures)
    mates = {"part": "beside", "beside": "part"}
    place = lines_elsewhere(statement, _given(statement), mates)["part"]
    assert place == ("total", {2024}, False)


def test_a_restated_line_takes_the_one_it_grew_by():
    lines = {"debt": 1983.0, "other": 277.0, "leases": 6.0}
    assert taken_over(2260.0, lines, {"other": [271.0]}) == {"leases": "other"}
    assert taken_over(2260.0, lines, {"other": [200.0]}) == {}
    assert taken_over(2266.0, lines, {"other": [271.0]}) == {}  # adds up with all three


def test_a_line_is_found_in_the_last_step_and_in_a_rounded_figure():
    M = 1e6
    lines = {"income": 100.25 * M, "other": 3.07 * M, "patents": -0.857 * M}
    earlier = {"other": [1.893 * M, 3.927 * M]}  # restated twice, by the patents last
    assert taken_over(103.32 * M, lines, earlier) == {"patents": "other"}
    lines = {"stock": -830.624 * M, "other": -6 * M, "leases": -2.917 * M}
    assert taken_over(-836.041 * M, lines, {"other": [-2.5 * M]}) == {"leases": "other"}


def test_one_line_that_was_all_of_the_subtotal_before_makes_it():
    figures = {
        "total": {2021: 100, 2022: 110, 2023: 120},
        "plant": {2021: 70, 2022: 75, 2023: 80},
        "other": {2021: 30, 2022: 35},
        "part": {2021: 30, 2022: 35, 2023: 40},
        "rest": {},
    }
    found = missing_subtotals(Statement(PATHS, figures))
    assert found == {("other", 2023): {"part": 40}}
    figures["other"][2022] = 36  # alike once is chance
    assert missing_subtotals(Statement(PATHS, figures)) == {}
