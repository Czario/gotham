"""What the totals say about the lines of a note (D-334 to D-337)."""

from gotham.domain.statements.line_places import lines_elsewhere, taken_over
from gotham.domain.statements.merged_lines import merged_away
from gotham.domain.statements.note_lines import (
    inside_the_other_line,
    lines_of_the_row_beside,
    taken_off_lines,
)
from gotham.domain.statements.section_totals import Statement

M = 1e6


def _statement(rows, taken_off=()):
    """``rows``: ``{row: (path, {period: millions})}``."""
    return Statement(
        {row: path for row, (path, _) in rows.items()},
        {row: {p: v * M for p, v in by.items()} for row, (_, by) in rows.items()},
        taken_off,
    )


def test_a_line_the_total_is_less_by_is_found_and_counted_so():
    rows = {
        "securities": ("001", {2010: 1281, 2011: 1825}),
        "with cash": ("001.001", {2010: 1593, 2011: 2176}),
        "cash": ("001.002", {2010: 312, 2011: 351}),
    }
    assert taken_off_lines(_statement(rows)) == {"cash"}
    counted = _statement(rows, ["cash"]).at(["with cash", "cash"], 2010)
    assert sum(counted.values()) == 1281 * M

    # once is chance, and a year in which both are parts speaks against it
    rows["securities"][1][2011] = 9999
    assert taken_off_lines(_statement(rows)) == set()
    rows["securities"][1].update({2011: 1825, 2012: 30})
    rows["with cash"][1][2012], rows["cash"][1][2012] = 20, 10
    assert taken_off_lines(_statement(rows)) == set()


def test_lines_that_leave_together_go_to_the_row_that_has_them():
    rows = {
        "other": ("001", {2020: 300, 2021: 1000}),
        "rent": ("001.001", {2020: 100, 2021: 279}),
        "taxes": ("001.002", {2020: 200, 2021: 721}),
        "transition": ("001.002.001", {2021: 435}),
        "benefits": ("001.003", {2020: 80, 2021: 245}),
        "interest": ("001.004", {2020: 31, 2021: 41}),
    }
    assert lines_of_the_row_beside(_statement(rows)) == {
        "benefits": "taxes",
        "interest": "taxes",
    }
    rows["other"][1][2020] = 380  # needed there once: no part of the taxes
    assert "benefits" not in lines_of_the_row_beside(_statement(rows))


def _rent(early, late):
    years = range(2010, 2014)
    current = dict(zip(years, early, strict=True))
    later = dict(zip(years, late, strict=True))
    return _statement(
        {
            "all": ("002", {}),
            "current": ("002.001", current),
            "wages": ("002.001.001", dict.fromkeys(years, 50)),
            "rent": ("002.001.002", dict(zip(years, (8, 9, 12, 14), strict=True))),
            "noncurrent": ("002.002", later),
            "taxes": ("002.002.001", dict.fromkeys(years, 70)),
            "held": ("001", later),
            "cash": ("001.001", dict.fromkeys(years, 70)),
        }
    )


def test_a_line_moves_to_another_section_in_the_periods_two_totals_say_so():
    given = {"rent": {y: f"{y}-12-31" for y in range(2010, 2014)}}
    place = lines_elsewhere(_rent((58, 59, 50, 50), (70, 70, 82, 84)), given)["rent"]
    assert place.under == "noncurrent"
    assert place.periods == {2012, 2013} and not place.whole
    # only one of the two sections is open: that can be anything
    assert not lines_elsewhere(_rent((58, 59, 50, 50), (70, 70, 70, 70)), given)


def test_a_figure_can_be_in_the_other_line_already():
    lines = {"wages": 895 * M, "taxes": 2915 * M, "other": 1196 * M, "leases": 341 * M}
    total = 5006 * M
    assert inside_the_other_line(total, lines, ["other"]) == {"leases": "other"}
    assert inside_the_other_line(total, lines, []) == {}
    # one million off is a sum by chance, unless the line is known to be there
    assert inside_the_other_line(total + M, lines, ["other"]) == {}
    near = inside_the_other_line(total + M, lines, ["other"], known=["leases"])
    assert near == {"leases": "other"}
    assert inside_the_other_line(total, {**lines, "leases": 0.0}, ["other"]) == {}
    # emptied before, although no line took it in
    del lines["leases"]
    emptied = {"leases": 341 * M}
    assert inside_the_other_line(total, lines, ["other"], emptied) == emptied.fromkeys(
        emptied, "other"
    )


def test_seventeen_is_not_eighteen():
    lines = {"taxes": 18 * M, "other": 19 * M, "leases": 600 * M}
    restated = {"other": [2 * M]}
    assert taken_over(619 * M, lines, restated) == {}
    assert taken_over(619 * M, {**lines, "taxes": 17 * M}, restated) == {
        "taxes": "other"
    }


def test_the_lines_a_filing_gives_win_over_one_that_another_note_shows():
    after = {"programs": 630.0, "wages": 297.0, "other": 510.0, "warranty": 39.0}
    column = {"programs", "wages", "other"}
    gone = merged_away(1725.0, 1437.0, {}, after, set(after), (), column)
    assert gone == {"warranty"}
    assert merged_away(1725.0, 1437.0, {}, after, set(after)) == set()
