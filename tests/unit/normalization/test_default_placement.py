"""No concept is inserted without a path and an order key (D-148)."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock
import pytest

from gotham.application.filings.steps.decide import make_decide_node
from gotham.domain.concepts.placement import default_placement, has_placement
from gotham.domain.filings.validation.findings import Finding
from gotham.domain.statements.models import ConceptDocument
from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

ROWS = [
    {"path": "001", "order_key": "a"},
    {"path": "001.001", "order_key": "a"},
    {"path": "002", "order_key": "b"},
    {"path": "555", "order_key": "z"},
]


@pytest.mark.parametrize(
    "parent, expected",
    [
        (None, ("003", "c")),
        ("001", ("001.002", "b")),
        ("002", ("002.001", "a")),
        ("555", ("003", "c")),  # never under a set-aside row
    ],
)
def test_the_default_is_the_next_free_slot(parent, expected):
    assert default_placement(ROWS, parent) == expected


def test_the_default_skips_the_reserved_numbers():
    assert default_placement([{"path": "403", "order_key": "a"}])[0] == "405"


@pytest.mark.parametrize(
    "path, order_key", [(None, "a"), ("001", None), ("", ""), ("x.y", "a")]
)
def test_an_incomplete_or_malformed_placement_is_not_one(path, order_key):
    assert not has_placement(path, order_key)


def _repo():
    connection = SimpleNamespace(target_db=mongomock.MongoClient()["t"])
    return ConceptRepository(connection, "concepts")


def _concept(name: str, **extra) -> ConceptDocument:
    return ConceptDocument(
        company_cik="1", statement_type="income", concept=name, **extra
    )


def test_every_inserted_concept_has_a_slot_of_its_own():
    repo = _repo()
    repo.insert(_concept("us-gaap:Revenues", path="001", order_key="a"))
    repo.insert(_concept("us-gaap:Unplaced"))
    repo.insert(_concept("us-gaap:SameSlot", path="001", order_key="a"))
    repo.insert(_concept("us-gaap:Child", parent_concept="us-gaap:Revenues"))

    stored = {d["concept"]: d for d in repo.collection.find()}
    assert {c: (d["path"], d["order_key"]) for c, d in stored.items()} == {
        "us-gaap:Revenues": ("001", "a"),
        "us-gaap:Unplaced": ("002", "b"),
        "us-gaap:SameSlot": ("003", "c"),
        "us-gaap:Child": ("001.001", "a"),
    }
    assert "default_placement" not in stored["us-gaap:Revenues"]
    assert stored["us-gaap:Unplaced"]["default_placement"] is True


def test_a_failed_hierarchy_agent_does_not_block_the_write():
    finding = Finding("unresolved_hierarchy", "high", "no checked tree")
    assert not finding.is_blocking


def test_decide_still_writes_a_statement_the_agent_could_not_place():
    node = make_decide_node()
    bundle = SimpleNamespace(statement_type="income", concepts=[{"concept": "a"}])
    out = node(
        {"bundles": [bundle], "hierarchy_plan": {"unresolved_statements": ["income"]}}
    )
    assert out["write_plan"]["statements"] == ["income"]


def test_a_failing_event_listener_does_not_change_the_decision():
    def broken(*args, **kwargs):
        raise RuntimeError("listener down")

    bundle = SimpleNamespace(statement_type="income", concepts=[{"concept": "a"}])
    out = make_decide_node(on_event=broken)({"bundles": [bundle]})
    assert out["write_plan"]["statements"] == ["income"]
