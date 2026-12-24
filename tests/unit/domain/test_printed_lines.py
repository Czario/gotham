"""Figures go to the line they were printed as (D-322)."""

from gotham.domain.concepts.printed_lines import (
    PrintedFigure,
    PrintedRow,
    figures_to_move,
)


def _row(name, label, place="cash", **figures):
    return PrintedRow(
        name,
        place,
        label,
        {
            period: PrintedFigure(f"{name}-{period}", value, printed, filing, filed)
            for period, (value, printed, filing, filed) in figures.items()
        },
    )


ACCRUED, OTHER = "accrued liabilities", "other long-term liabilities"


def _swapped():
    return [
        _row(
            "line",
            ACCRUED,
            q1=(8, OTHER, "A1", "2017-05"),
            q2=(9, OTHER, "A2", "2017-08"),
            q4=(2, ACCRUED, "A4", "2018-02"),
            q5=(5, ACCRUED, "A5", "2018-05"),
        ),
        _row(
            "second",
            ACCRUED,
            q1=(-87, ACCRUED, "A1", "2017-05"),
            q2=(96, ACCRUED, "A2", "2017-08"),
        ),
        _row("other", OTHER, q4=(481, OTHER, "A4", "2018-02")),
    ]


def test_figures_of_swapped_tags_go_to_the_line_they_were_printed_as():
    moves = figures_to_move(_swapped())
    assert dict(moves.rows) == {
        "line-q1": "other",
        "second-q1": "line",
        "line-q2": "other",
        "second-q2": "line",
    }
    # a place is free before the next figure takes it
    order = [figure for figure, _ in moves.rows]
    assert order.index("line-q1") < order.index("second-q1")
    assert moves.touched == {"line", "second", "other"} and not moves.dropped


def test_nothing_moves_onto_another_figure_or_without_its_one_line():
    line, second, _ = _swapped()
    taken = _row("other", OTHER, q1=(1, OTHER, "A9", ""), q2=(1, OTHER, "A9", ""))
    assert figures_to_move([line, second, taken]).rows == []
    assert figures_to_move([line, second]).rows == []
    elsewhere = _row("other", OTHER, place="notes")
    assert figures_to_move([line, second, elsewhere]).rows == []
    twice = [_row("other", OTHER), _row("other2", OTHER)]
    assert figures_to_move([line, second, *twice]).rows == []


def test_two_lines_one_filing_prints_under_one_label_stay_two():
    line, second, other = _swapped()
    line.figures["q7"] = PrintedFigure("line-q7", 30, ACCRUED, "A7", "2019")
    second.figures["q7"] = PrintedFigure("second-q7", 40, ACCRUED, "A7", "2019")
    assert figures_to_move([line, second, other]).rows == []


def test_the_newer_figure_counts_once_the_rows_are_one_line():
    line, second, other = _swapped()
    line.figures["q3"] = PrintedFigure("line-q3", -24, ACCRUED, "A8", "2018-11")
    second.figures["q3"] = PrintedFigure("second-q3", 26, ACCRUED, "A3", "2017-11")
    moves = figures_to_move([line, second, other])
    assert moves.restated == [("line-q3", "second-q3")]
    assert moves.dropped == ["second-q3"]
