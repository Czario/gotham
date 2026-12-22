"""Rows with one label are told apart by the ancestor that differs."""

from __future__ import annotations

from gotham.infrastructure.storage.mongo.earnings_values import (
    _ancestor_labels,
    _distinguishing_parent_label,
)

HEADS = {
    "001": "Revenue",
    "001.001": "By product",
    "002": "Cost of revenue",
    "002.001": "By product",
}


def test_ancestors_are_listed_from_the_top_and_unnamed_ones_left_out():
    assert _ancestor_labels("001.001.003", HEADS) == ["Revenue", "By product"]
    assert _ancestor_labels("009.001", HEADS) == []
    assert _ancestor_labels("", HEADS) == []


def test_the_first_ancestor_that_differs_names_the_row():
    hardware = ["001.001.001", "002.001.001"]
    assert _distinguishing_parent_label(hardware[0], hardware, HEADS) == "Revenue"
    assert (
        _distinguishing_parent_label(hardware[1], hardware, HEADS) == "Cost of revenue"
    )


def test_rows_under_the_same_ancestors_have_no_distinguishing_label():
    same = ["001.001.001", "001.001.002"]
    assert _distinguishing_parent_label(same[0], same, HEADS) == ""
    # a row without ancestors beside one that has some
    assert _distinguishing_parent_label("003", ["003", "001.001"], HEADS) == ""
