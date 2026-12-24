"""A new row follows the stored path of its parent row (D-205)."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock

from gotham.application.normalization.service_persist import PersistMixin

CIK = "0000000001"
NET = "us-gaap:PpeNet"
GROSS = "us-gaap:PpeGross"
ACCUM = "us-gaap:PpeAccum"
HEADER = "custom:PpeSegmentation"


def _setup(stored_net_path="001.002.001"):
    col = mongomock.MongoClient().db.concepts
    base = {"cik": CIK, "statement_type": "balancesheet", "dimension_concept": False}
    col.insert_one({**base, "concept": NET, "path": stored_net_path})
    new = [
        (GROSS, NET, "003.005.005.001"),
        (ACCUM, NET, "003.005.005.002"),
        (HEADER, GROSS, "003.005.005.001.001"),
    ]
    items, ids = [], []
    for concept, parent, path in new:
        ids.append(
            col.insert_one({**base, "concept": concept, "path": path}).inserted_id
        )
        items.append({"concept": concept, "parent_concept": parent, "path": path})
    return SimpleNamespace(collection=col), items, ids


def _paths(repo):
    return {d["concept"]: d["path"] for d in repo.collection.find({})}


def test_new_rows_move_under_the_stored_parent_with_their_subtree():
    repo, items, ids = _setup()
    PersistMixin._rehome_under_parents(repo, CIK, "balancesheet", items, ids)
    paths = _paths(repo)
    assert paths[NET] == "001.002.001"
    assert paths[GROSS] == "001.002.001.001"
    assert paths[ACCUM] == "001.002.001.002"
    assert paths[HEADER] == "001.002.001.001.001"


def test_rows_already_under_their_parent_are_left_alone():
    repo, items, ids = _setup(stored_net_path="003.005.005")
    before = _paths(repo)
    PersistMixin._rehome_under_parents(repo, CIK, "balancesheet", items, ids)
    assert _paths(repo) == before


def test_a_part_stored_at_the_top_level_moves_under_its_line():
    """D-220: the agent had left a proven part of a line among the roots."""
    col = mongomock.MongoClient().db.concepts
    base = {"cik": CIK, "statement_type": "income", "dimension_concept": False}
    col.insert_one({**base, "concept": NET, "path": "006"})
    part = col.insert_one({**base, "concept": GROSS, "path": "101"}).inserted_id
    items = [{"concept": GROSS, "parent_concept": NET, "path": "101"}]
    PersistMixin._rehome_under_parents(
        SimpleNamespace(collection=col), CIK, "income", items, [part]
    )
    assert col.find_one({"_id": part})["path"] == "006.001"


def test_only_a_part_without_a_parent_takes_the_proven_one():
    items = [
        {"concept": GROSS, "note_parent": NET, "parent_concept": None},
        {"concept": ACCUM, "note_parent": NET, "parent_concept": HEADER},
        {"concept": HEADER},
    ]
    PersistMixin._apply_note_parents(items)
    assert [i.get("parent_concept") for i in items] == [NET, HEADER, None]


def _parts(part_was_stored=False):
    """A total with a new tag; its old tag is now the larger of its two parts."""
    col = mongomock.MongoClient().db.concepts
    base = {"cik": CIK, "statement_type": "balancesheet", "dimension_concept": False}
    rows = [
        ("x:Assets", None, "001"),
        ("x:Total", None, "001.009"),
        ("x:Amount", "x:Total", "001.010"),
        ("x:Cost", "x:Amount", "001.010.001"),
        ("x:Method", "x:Total", "001.010.002"),
    ]
    items, ids = [], []
    for concept, part_of, path in rows:
        ids.append(
            col.insert_one({**base, "concept": concept, "path": path}).inserted_id
        )
        items.append({"concept": concept, "note_parent": part_of, "path": path})
    before = set(ids if part_was_stored else ids[:2])
    PersistMixin._place_new_parts(
        SimpleNamespace(collection=col), CIK, "balancesheet", items, ids, before
    )
    return {d["concept"]: d["path"] for d in col.find({})}


def test_new_parts_stand_under_the_line_they_add_up_to():
    assert _parts() == {
        "x:Assets": "001",
        "x:Total": "001.009",
        "x:Amount": "001.009.001",
        "x:Cost": "001.009.001.001",
        "x:Method": "001.009.002",
    }


def test_rows_of_earlier_filings_are_not_moved():
    assert _parts(part_was_stored=True)["x:Amount"] == "001.010"


def test_a_filing_read_again_places_its_own_rows_as_on_the_first_read():
    values = mongomock.MongoClient().db.values
    scope = {"cik": CIK, "statement_type": "balancesheet"}
    old, new = {"accession_number": "a-old"}, {"accession_number": "a-new"}
    values.insert_many(
        [
            {**scope, "concept_id": "total", **old},
            {**scope, "concept_id": "total", **new},
            {**scope, "concept_id": "restated", **new, "revisions": [old, new]},
            {**scope, "concept_id": "part", **new, "revisions": [new]},
        ]
    )
    assert PersistMixin._rows_only_of(values, scope, "a-new") == {"part"}
    assert PersistMixin._rows_only_of(values, scope, None) == set()
