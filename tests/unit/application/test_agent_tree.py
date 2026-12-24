"""What is taken from the tree of a hierarchy agent (D-259, D-262)."""

import pytest

from gotham.application.filings.steps.agent_tree import new_plan_rows, only_adds


def _row(concept, path, parent=None):
    return {"concept": concept, "path": path, "order_key": "a", "parent": parent}


STORED = {"rows": [_row("Assets", "001"), _row("Cash", "001.001", "Assets")]}


def _tree(*added, stored=STORED["rows"]):
    return {"rows": [*stored, *added], "dims": []}


def test_a_tree_that_only_adds_lines_is_used():
    assert only_adds(_tree(_row("Goodwill", "001.002", "Assets")), STORED, {})


def test_a_line_renamed_by_a_merge_is_still_the_stored_line():
    renamed = [STORED["rows"][0], _row("CashNew", "001.001", "Assets")]
    assert only_adds(_tree(stored=renamed), STORED, {"Cash": "CashNew"})
    assert not only_adds(_tree(stored=renamed), STORED, {})


@pytest.mark.parametrize(
    "tree",
    [
        None,
        {"rows": []},
        _tree(stored=STORED["rows"][:1]),  # a stored line is gone
        _tree(stored=[STORED["rows"][0], _row("Cash", "002")]),  # moved
        _tree(_row("Goodwill", None, "Assets")),  # not placed
        _tree(_row("Goodwill", "001.001", "Assets")),  # on another line's place
        _tree(_row("A", "001.002"), _row("B", "001.002")),
    ],
)
def test_a_half_applied_tree_is_not(tree):
    assert not only_adds(tree, STORED, {})


def test_a_stored_line_the_filing_does_not_report_is_not_written_with_it():
    rows = [
        _row("Reported before", "001"),
        _row("Broken down here", "002"),
        _row("custom:Header", "002.001"),
        _row("New", "003"),
    ]
    stored = {"Reported before", "Broken down here"}
    members = [{"concept": "x:Europe", "parent_concept": "Broken down here"}]

    kept = [r["concept"] for r in new_plan_rows(rows, stored, members)]

    assert kept == ["Broken down here", "custom:Header", "New"]
