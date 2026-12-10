"""NetIncomeLoss and ProfitLoss are never merged by an alias (D-184)."""

from __future__ import annotations

import mongomock
import pytest

from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository
from gotham.interface.scripts.normalization import repair_net_income_aliases as fix

CIK = "0001321655"


@pytest.fixture
def db():
    return mongomock.MongoClient()["normalize_data"]


class _Conn:
    def __init__(self, db):
        self.target_db = db


def _profit_loss_row(db, aliases):
    return db.normalized_concepts_annual.insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept": "us-gaap:ProfitLoss",
            "dimension_concept": False,
            "path": "012",
            "label": "Net loss",
            "aliases": aliases,
        }
    ).inserted_id


def test_a_stale_alias_no_longer_routes_net_income_onto_the_profit_loss_row(db):
    row = _profit_loss_row(db, ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss"])
    repo = ConceptRepository(_Conn(db), "normalized_concepts_annual")
    assert repo.find_existing(CIK, "income", "us-gaap:NetIncomeLoss") is None
    # the row itself is still found under its own tag
    assert repo.find_existing(CIK, "income", "us-gaap:ProfitLoss")["_id"] == row


def test_a_harmless_alias_still_matches(db):
    row = _profit_loss_row(db, ["us-gaap:SomeOldTag"])
    repo = ConceptRepository(_Conn(db), "normalized_concepts_annual")
    assert repo.find_existing(CIK, "income", "us-gaap:SomeOldTag")["_id"] == row


def test_repair_dry_run_lists_and_apply_removes_only_the_merged_alias(db):
    row = _profit_loss_row(
        db, ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss", "us-gaap:SomeOldTag"]
    )
    assert fix.repair(db)["rows_with_merged_alias"] == 1
    assert (
        "us-gaap:NetIncomeLoss"
        in db.normalized_concepts_annual.find_one({"_id": row})["aliases"]
    )
    stats = fix.repair(db, apply=True)
    assert stats["aliases_removed"] == 1
    assert db.normalized_concepts_annual.find_one({"_id": row})["aliases"] == [
        "us-gaap:ProfitLoss",
        "us-gaap:SomeOldTag",
    ]
    assert fix.repair(db).get("rows_with_merged_alias", 0) == 0
