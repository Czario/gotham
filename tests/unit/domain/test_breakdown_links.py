"""Breakdown links that name the wrong total (D-345)."""

import pytest

from gotham.domain.concepts.breakdown_links import plan_breakdown_links

Q1, Q2 = (2026, 1), (2026, 2)


def _total(line_id, path, **extra):
    return {
        "_id": line_id,
        "line_id": line_id,
        "concept": line_id,
        "path": path,
    } | extra


def _member(line_id, path, signature="segment=co:x"):
    return _total(line_id, path, dimension_concept=True, dimension_signature=signature)


def _lines(**links):
    return [{"line_id": i, "breakdown_of": total} for i, total in links.items()]


def _plan(rows, lines, figures, cadence="quarterly"):
    return plan_breakdown_links({cadence: rows}, lines, {cadence: figures})


REVENUE, COSTS = _total("revenue", "001"), _total("costs", "017.005")
FIGURES = {
    "revenue": {Q1: 100.0, Q2: 110.0},
    "costs": {Q1: 60.0, Q2: 70.0},
    "cloud": {Q1: 20.0, Q2: 25.0},
    "services": {Q1: 80.0, Q2: 85.0},
}


def test_a_link_to_a_line_elsewhere_follows_the_place():
    rows = [
        REVENUE,
        COSTS,
        _member("services", "001.001"),
        _member("cloud", "001.002"),
    ]
    lines = _lines(revenue=None, costs=None, cloud="costs", services="costs")

    assert _plan(rows, lines, FIGURES) == {"cloud": "revenue", "services": "revenue"}


def test_a_second_run_changes_nothing():
    rows = [REVENUE, COSTS, _member("cloud", "001.002")]

    assert _plan(rows, _lines(revenue=None, cloud="revenue"), FIGURES) == {}


def test_a_link_to_a_wider_total_above_stays():
    rows = [REVENUE, _total("part", "001.001"), _member("cloud", "001.001.001")]
    figures = FIGURES | {"part": {Q1: 50.0, Q2: 50.0}}

    assert _plan(rows, _lines(cloud="revenue"), figures) == {}


@pytest.mark.parametrize("parts_in_the_first_quarter", [0, 1])
def test_a_link_the_figures_prove_stays(parts_in_the_first_quarter):
    # they stand under all liabilities and add up to one liability
    rows = [
        _total("liabilities", "002"),
        _total("notes", "002.010"),
        _member("a", "002.005.001"),
        _member("b", "002.005.002"),
        _member("old", "002.005.003"),
    ]
    figures = {
        "liabilities": {Q1: 900.0, Q2: 1000.0},
        "notes": {Q1: 28.0, Q2: 30.0},
        "a": {Q2: 10.0},
        "b": {Q2: 20.0},
        "old": {Q1: 4.0} if parts_in_the_first_quarter else {},
    }

    lines = _lines(a="notes", b="notes", old="notes")
    assert _plan(rows, lines, figures) == {}


def test_a_part_on_another_axis_is_not_added():
    rows = [
        _total("liabilities", "002"),
        _total("notes", "002.010"),
        _member("a", "002.005.001"),
        _member("b", "002.005.002"),
        _member("us", "002.005.003", "country=us"),
    ]
    figures = {
        "liabilities": {Q1: 900.0},
        "notes": {Q1: 30.0},
        "a": {Q1: 10.0},
        "b": {Q1: 20.0},
        "us": {Q1: 5.0},
    }

    plan = _plan(rows, _lines(a="notes", b="notes", us="notes"), figures)

    assert plan == {"us": "liabilities"}


def test_a_total_without_figures_for_the_period_is_passed_over():
    rows = [REVENUE, _total("empty", "001.001"), COSTS, _member("cloud", "001.001.002")]

    plan = _plan(rows, _lines(cloud="costs"), FIGURES | {"empty": {(2012, 1): 5.0}})

    assert plan == {"cloud": "revenue"}


@pytest.mark.parametrize("path", ["404.001", "555", "016.008"])
def test_a_row_without_a_place_keeps_its_link(path):
    rows = [REVENUE, COSTS, _total("parked", "404"), _member("cloud", path)]
    figures = FIGURES | {"parked": {Q1: 5.0}}

    assert _plan(rows, _lines(cloud="costs"), figures) == {}


def test_a_row_without_figures_keeps_its_link():
    rows = [REVENUE, COSTS, _member("cloud", "001.002")]

    assert _plan(rows, _lines(cloud="costs"), {"revenue": {Q1: 1.0}}) == {}


def test_two_totals_on_one_path_decide_nothing():
    rows = [REVENUE, _total("sales", "001"), COSTS, _member("cloud", "001.002")]
    figures = FIGURES | {"sales": {Q1: 99.0}}

    assert _plan(rows, _lines(cloud="costs"), figures) == {}


def test_cadences_that_disagree_change_nothing():
    member = _member("cloud", "001.002")
    gone = _lines(cloud="gone")
    rows = {"annual": [REVENUE, member], "quarterly": [_total("costs", "001"), member]}
    figures = {"annual": FIGURES, "quarterly": FIGURES}

    assert plan_breakdown_links(rows, gone, figures) == {}
    del rows["quarterly"]
    assert plan_breakdown_links(rows, gone, figures) == {"cloud": "revenue"}


def test_an_empty_row_does_not_outvote_one_with_figures():
    rows = {
        "annual": [REVENUE, _member("cloud", "001.002")],
        "quarterly": [_total("costs", "001"), _member("cloud", "001.002")],
    }
    figures = {"annual": FIGURES, "quarterly": {"costs": FIGURES["costs"]}}

    plan = plan_breakdown_links(rows, _lines(cloud="costs"), figures)

    assert plan == {"cloud": "revenue"}


def test_a_link_to_a_merged_line_means_the_line_that_took_it_in():
    rows = [REVENUE, _member("cloud", "001.002")]
    lines = _lines(cloud="old", revenue=None) + [
        {"line_id": "old", "merged_into": {"line_id": "revenue", "by": "load"}}
    ]

    assert _plan(rows, lines, FIGURES) == {}


def test_a_line_without_a_link_gets_none():
    rows = [REVENUE, _member("cloud", "001.002")]

    assert _plan(rows, _lines(cloud=None), FIGURES) == {}
