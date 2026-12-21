"""ConceptRepository.find_existing, step 4: the label fallback (C11f).

After exact, alias and canonical lookups miss, a placed line item is matched
by cleaned label within the statement, skipping polluted (404/555) paths.
"""

from __future__ import annotations

from types import SimpleNamespace

from gotham.infrastructure.storage.mongo.normalization_repos import (
    _POLLUTED_PATH_RX,
    ConceptRepository,
)


class _Coll:
    def __init__(self, docs):
        self.docs = docs
        self.queries = []

    def find_one(self, query):
        self.queries.append(("find_one", query))
        return None

    def find(self, query, projection=None):
        self.queries.append(("find", query))
        if "$or" in query and any("concept" in clause for clause in query["$or"]):
            wanted = {
                clause["concept"] for clause in query["$or"] if "concept" in clause
            }
            return iter([d for d in self.docs if d.get("concept") in wanted])
        if "concept" in query:
            return iter([d for d in self.docs if d.get("concept") == query["concept"]])
        return iter(self.docs)


def _repo(docs):
    coll = _Coll(docs)
    conn = SimpleNamespace(target_db={"concepts": coll})
    return ConceptRepository(conn, "concepts"), coll


def test_label_fallback_skips_polluted_rows_and_keeps_the_parent_scope():
    parent = {
        "concept": "us-gaap:Revenues",
        "label": "Revenues",
        "path": "001",
        "dimension_concept": False,
    }
    polluted = {"label": "Net sales", "path": "001.404.002"}
    good = {"label": "  Net   sales ", "path": "001.002"}
    repo, coll = _repo([parent, polluted, good])
    found = repo.find_existing(
        "0000320193",
        "income",
        "us-gaap:SomeNewTag",
        parent_concept="us-gaap:Revenues",
        label="Net sales",
    )
    assert found is good
    kind, query = coll.queries[-1]
    assert kind == "find"
    assert query == {
        "cik": "0000320193",
        "statement_type": "income",
        "dimension_concept": False,
        "path": {"$not": _POLLUTED_PATH_RX},
    }
    assert "parent_concept" not in query


def test_label_fallback_finds_nothing():
    repo, coll = _repo([{"label": "Other", "path": "001"}])
    assert repo.find_existing("1", "income", "us-gaap:X", label="Net sales") is None
    assert coll.queries[-1][0] == "find"


def test_no_label_fallback_for_dimensional_or_custom_concepts():
    for kwargs in (
        {"concept": "us-gaap:X", "dimension_concept": True},
        {"concept": "custom:Header"},
    ):
        repo, coll = _repo([{"label": "Net sales", "path": "001"}])
        assert repo.find_existing("1", "income", label="Net sales", **kwargs) is None
        assert all(kind == "find_one" for kind, _ in coll.queries)
