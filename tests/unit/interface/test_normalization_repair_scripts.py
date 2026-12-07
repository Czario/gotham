"""The normalization repair scripts (F3d, D-125), on mongomock.

Moved from ``normalization/scripts/`` to ``interface/scripts/normalization/``.
Each is a dry run by default (counts, writes nothing) and writes only with
``--apply``; ``main`` reads ``MONGODB_URI`` / ``DATABASE_NAME``.
"""

from __future__ import annotations

import mongomock
import pytest
from bson import ObjectId

from gotham.interface.scripts.normalization import (
    backfill_dimension_parents as dim_parents,
)
from gotham.interface.scripts.normalization import (
    backfill_parent_linkage as linkage,
)
from gotham.interface.scripts.normalization import (
    prune_disclosure_dimensions as prune,
)
from gotham.interface.scripts.normalization import repair_orphan_values as orphans

CIK = "0000000001"


@pytest.fixture
def db():
    return mongomock.MongoClient()["normalize_data"]


def _snapshot(db):
    return {
        name: sorted(map(repr, db[name].find())) for name in db.list_collection_names()
    }


def _patch_client(monkeypatch, module, db):
    monkeypatch.setenv("MONGODB_URI", "mongodb://example.invalid/")
    monkeypatch.setenv("DATABASE_NAME", "normalize_data")
    monkeypatch.setattr(module, "create_mongo_client", lambda *a, **k: db.client)


# ── repair_orphan_values ─────────────────────────────────────────────────────


def _orphan_db(db, *, with_target: bool, with_duplicate: bool = False):
    q_id = ObjectId()
    db.normalized_concepts_quarterly.insert_one(
        {"_id": q_id, "cik": CIK, "statement_type": "income", "concept": "Rev"}
    )
    target = None
    if with_target:
        target = db.normalized_concepts_annual.insert_one(
            {"cik": CIK, "statement_type": "income", "concept": "Rev"}
        ).inserted_id
    if with_duplicate:
        db.concept_values_annual.insert_one(
            {
                "cik": CIK,
                "concept_id": target,
                "reporting_period": {"fiscal_year": 2024},
            }
        )
    # an annual value pointing at the quarterly concept id: an orphan
    orphan = db.concept_values_annual.insert_one(
        {"cik": CIK, "concept_id": q_id, "reporting_period": {"fiscal_year": 2024}}
    ).inserted_id
    db.concept_values_annual.insert_one(
        {"cik": CIK, "concept_id": ObjectId(), "reporting_period": {}}
    )  # unresolvable
    return orphan, target


def test_orphans_dry_run_writes_nothing(db):
    _orphan_db(db, with_target=False)
    before = _snapshot(db)
    stats = orphans.repair(db)
    assert stats == {
        "10-K_orphans": 2,
        "unresolved": 1,
        "concepts_created": 1,
        "10-Q_orphans": 0,
    }
    assert _snapshot(db) == before


def test_orphans_apply_creates_a_mirror_concept_and_repoints(db):
    orphan, _ = _orphan_db(db, with_target=False)
    stats = orphans.repair(db, apply=True)
    assert stats["concepts_created"] == 1 and stats["repointed"] == 1
    mirror = db.normalized_concepts_annual.find_one({"concept": "Rev"})
    assert mirror["form_type"] == "10-K"
    assert (
        db.concept_values_annual.find_one({"_id": orphan})["concept_id"]
        == mirror["_id"]
    )


def test_orphans_apply_repoints_to_an_existing_concept_or_drops_a_duplicate(db):
    orphan, target = _orphan_db(db, with_target=True)
    assert orphans.repair(db, cik=CIK, apply=True)["repointed"] == 1
    assert db.concept_values_annual.find_one({"_id": orphan})["concept_id"] == target

    db2 = mongomock.MongoClient()["d2"]
    orphan2, _ = _orphan_db(db2, with_target=True, with_duplicate=True)
    assert orphans.repair(db2, apply=True)["duplicates_removed"] == 1
    assert db2.concept_values_annual.find_one({"_id": orphan2}) is None


def test_orphans_quarterly_period_key_includes_the_quarter():
    v = {"reporting_period": {"fiscal_year": 2024, "quarter": 2}}
    assert orphans._period_key(v, "10-Q") == {
        "reporting_period.fiscal_year": 2024,
        "reporting_period.quarter": 2,
    }
    assert orphans._period_key(v, "10-K") == {"reporting_period.fiscal_year": 2024}


def test_orphans_main(monkeypatch, db, capsys):
    _patch_client(monkeypatch, orphans, db)
    _orphan_db(db, with_target=False)
    assert orphans.main([]) == 0
    assert "DRY-RUN" in capsys.readouterr().out


# ── backfill_dimension_parents ───────────────────────────────────────────────


def _dimension_db(db):
    parent = db.normalized_concepts_annual.insert_one(
        {"cik": CIK, "concept": "Revenue", "dimension_concept": False, "path": "001"}
    ).inserted_id
    ids = db.normalized_concepts_annual.insert_many(
        [
            {"cik": CIK, "dimension_concept": True, "concept_id": parent},
            {"cik": CIK, "dimension_concept": True, "path": "001.001"},
            {"cik": CIK, "dimension_concept": True, "concept_name": "Cost"},
            {"cik": CIK, "dimension_concept": True},
            {"cik": CIK, "dimension_concept": True, "parent_concept": "Kept"},
        ]
    ).inserted_ids
    return ids


def test_dimension_parents_dry_run_then_apply(db):
    ids = _dimension_db(db)
    before = _snapshot(db)
    stats = dim_parents.backfill(db)
    assert stats == {
        "normalized_concepts_annual_filled": 3,
        "normalized_concepts_annual_unresolved": 1,
    }
    assert _snapshot(db) == before
    dim_parents.backfill(db, cik=CIK, apply=True)
    got = [
        db.normalized_concepts_annual.find_one({"_id": i}).get("parent_concept")
        for i in ids
    ]
    assert got == ["Revenue", "Revenue", "Cost", None, "Kept"]
    assert dim_parents._parent_path("001") == ""


def test_dimension_parents_main(monkeypatch, db, capsys):
    _patch_client(monkeypatch, dim_parents, db)
    _dimension_db(db)
    assert dim_parents.main([]) == 0
    assert "Re-run with --apply" in capsys.readouterr().out


# ── prune_disclosure_dimensions ──────────────────────────────────────────────


def test_prune_dry_run_then_apply(db, monkeypatch, capsys):
    member = db.normalized_concepts_annual.insert_one(
        {
            "cik": CIK,
            "dimension_concept": True,
            "concept": "us-gaap:InterestRateContractMember",
        }
    ).inserted_id
    keep = db.normalized_concepts_annual.insert_one(
        {"cik": CIK, "dimension_concept": True, "concept": "ProductMember"}
    ).inserted_id
    db.concept_values_annual.insert_many(
        [{"concept_id": member}, {"concept_id": member}, {"concept_id": keep}]
    )
    before = _snapshot(db)
    assert prune.prune(db) == {"concepts_deleted": 1, "values_deleted": 2}
    assert _snapshot(db) == before

    _patch_client(monkeypatch, prune, db)
    assert prune.main(["--apply", "--cik", CIK]) == 0
    assert db.normalized_concepts_annual.count_documents({}) == 1
    assert db.concept_values_annual.count_documents({}) == 1
    assert "APPLYING" in capsys.readouterr().out


# ── backfill_parent_linkage ──────────────────────────────────────────────────


def test_parent_linkage_dry_run_then_apply(db, capsys):
    col = db.normalized_concepts_quarterly
    root = col.insert_one(
        {"cik": CIK, "statement_type": "income", "path": "001", "concept": "Rev"}
    ).inserted_id
    child = col.insert_one(
        {"cik": CIK, "statement_type": "income", "path": "001.001", "concept": "Prod"}
    ).inserted_id
    col.insert_many(
        [
            {"cik": CIK, "statement_type": "income", "path": "001", "concept": "Dup"},
            {"cik": CIK, "statement_type": "income", "path": "009.001", "concept": "O"},
            {"cik": CIK, "statement_type": "income", "path": "555.001", "concept": "S"},
            {"cik": CIK, "statement_type": "income", "concept": "NoPath"},
        ]
    )
    before = _snapshot(db)
    stats = linkage.backfill(db)
    assert stats == {"duplicate_paths": 1, "updated": 1, "orphans": 1}
    assert _snapshot(db) == before
    linkage.backfill(db, cik=CIK, apply=True)
    assert col.find_one({"_id": child})["parent_concept_id"] == root
    assert linkage.backfill(db)["unchanged"] == 1
    assert "ORPHAN 009.001" in capsys.readouterr().out


def test_parent_linkage_main_needs_the_database_settings(monkeypatch, db, capsys):
    monkeypatch.delenv("MONGODB_URI", raising=False)
    monkeypatch.setattr("sys.argv", ["backfill_parent_linkage"])
    assert linkage.main() == 2
    _patch_client(monkeypatch, linkage, db)
    assert linkage.main() == 0
    assert "[DRY-RUN]" in capsys.readouterr().out
