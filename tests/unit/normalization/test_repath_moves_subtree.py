"""A row the hierarchy agent moves takes its stored children along (D-206)."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock

from gotham.application.normalization.service_persist import PersistMixin


def _service(rows):
    db = mongomock.MongoClient().db
    q = SimpleNamespace(collection=db.q)
    a = SimpleNamespace(collection=db.a)
    db.q.insert_many(rows)
    return SimpleNamespace(
        quarterly_concept_repo=q,
        annual_concept_repo=a,
        _get_concept_repo_by_form_type=lambda form: q if form == "10-Q" else a,
    )


def _row(i, path, concept):
    return {
        "_id": i,
        "cik": "1",
        "statement_type": "balancesheet",
        "path": path,
        "concept": concept,
    }


def test_members_follow_their_line_to_its_new_path():
    svc = _service(
        [
            _row(1, "003.001.004", "us-gaap:AccountsReceivableNetCurrent"),
            _row(2, "003.001.004.001", "custom:ReceivableHeader"),
            _row(3, "003.001.004.001.001", "x:AmazonMember"),
            _row(4, "003.001.005", "us-gaap:Other"),
        ]
    )
    PersistMixin.apply_hierarchy_updates(
        svc,  # type: ignore[arg-type]
        [{"_id": 1, "path": "003.004.005", "form_type": "10-Q"}],
    )
    paths = {d["_id"]: d["path"] for d in svc.quarterly_concept_repo.collection.find()}
    assert paths == {
        1: "003.004.005",
        2: "003.004.005.001",
        3: "003.004.005.001.001",
        4: "003.001.005",
    }


def test_a_child_the_agent_placed_itself_is_not_moved_again():
    svc = _service(
        [
            _row(1, "003.001", "a:Line"),
            _row(2, "003.001.001", "a:Child"),
        ]
    )
    PersistMixin.apply_hierarchy_updates(
        svc,  # type: ignore[arg-type]
        [
            {"_id": 1, "path": "003.002", "form_type": "10-Q"},
            {"_id": 2, "path": "009.001", "form_type": "10-Q"},
        ],
    )
    paths = {d["_id"]: d["path"] for d in svc.quarterly_concept_repo.collection.find()}
    assert paths == {1: "003.002", 2: "009.001"}
