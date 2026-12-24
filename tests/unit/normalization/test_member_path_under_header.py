"""A member's path follows the stored row of its grouping header (D-203)."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock

from gotham.application.normalization.service_dimensions import DimensionalMixin

CIK = "0000000001"


def _repo(rows):
    col = mongomock.MongoClient().db.concepts
    if rows:
        col.insert_many(rows)
    return SimpleNamespace(collection=col)


def _row(concept, path, dim=False):
    return {
        "cik": CIK,
        "statement_type": "income",
        "concept": concept,
        "path": path,
        "dimension_concept": dim,
    }


def _under(repo, header, path):
    return DimensionalMixin._path_under_header(repo, CIK, "income", header, path)


def test_member_numbered_under_another_header_moves_to_the_stored_one():
    repo = _repo(
        [
            _row("custom:RevenueSegmentSegmentation", "001.001"),
            _row("custom:RevenueProductSegmentation", "001.003"),
            _row("a:Existing", "001.003.001", dim=True),
        ]
    )
    assert _under(repo, "custom:RevenueProductSegmentation", "001.001.002") == (
        "001.003.002"
    )


def test_member_already_under_its_header_keeps_its_path():
    repo = _repo([_row("custom:RevenueProductSegmentation", "001.003")])
    assert _under(repo, "custom:RevenueProductSegmentation", "001.003.005") == (
        "001.003.005"
    )


def test_unknown_header_or_no_header_leaves_the_path_alone():
    repo = _repo([])
    assert _under(repo, "custom:Missing", "001.001.002") == "001.001.002"
    assert _under(repo, None, "001.001.002") == "001.001.002"


def test_a_member_is_never_placed_under_another_line():
    """D-262: there the next filing did not find it and stored it once more."""
    repo = _repo(
        [
            {**_row("us-gaap:ShareBasedCompensation", "023"), "_id": "other"},
            _row("custom:CompensationSegmentation", "023.001"),
            {**_row("us-gaap:AllocatedCompensation", "018"), "_id": "line"},
        ]
    )

    def place(path):
        return DimensionalMixin._path_under_header(
            repo, CIK, "income", "custom:CompensationSegmentation", path, "line"
        )

    assert place("023.001.004") == "018.001"
    repo.collection.insert_one(_row("custom:CompensationSegmentation", "018.001"))
    assert place("023.001.004") == "018.001.001"
