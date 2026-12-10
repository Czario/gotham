"""One line item stored once, whatever prefix or capitalisation its tag came with (D-191)."""

import mongomock
import pytest

from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

CIK = "0000000001"


class _Conn:
    def __init__(self, db):
        self.target_db = db


@pytest.fixture
def repo():
    db = mongomock.MongoClient()["d"]
    return db, ConceptRepository(_Conn(db), "normalized_concepts_annual")


def _row(db, concept, statement="balancesheet", path="001.001", dim=False):
    return db.normalized_concepts_annual.insert_one(
        {
            "cik": CIK,
            "statement_type": statement,
            "concept": concept,
            "dimension_concept": dim,
            "path": path,
        }
    ).inserted_id


def test_a_renamed_prefix_finds_the_existing_row(repo):
    db, r = repo
    row = _row(db, "old:EquitySecuritiesCarryingValue")
    found = r.find_existing(CIK, "balancesheet", "new:EquitySecuritiesCarryingValue")
    assert found and found["_id"] == row


def test_capitalisation_and_a_standard_tag_of_the_same_name_match(repo):
    db, r = repo
    row = _row(db, "x:PropertyRightofUseAsset")
    assert (
        r.find_existing(CIK, "balancesheet", "us-gaap:PropertyRightOfUseAsset")["_id"]
        == row
    )


def test_different_names_statements_and_dimension_rows_do_not_match(repo):
    db, r = repo
    _row(db, "x:Goodwill")
    assert r.find_existing(CIK, "balancesheet", "x:GoodwillImpaired") is None
    assert r.find_existing(CIK, "income", "y:Goodwill") is None
    _row(db, "x:Segment", dim=True, path="001.002")
    assert r.find_existing(CIK, "balancesheet", "y:Segment") is None


def test_net_income_measures_stay_apart(repo):
    db, r = repo
    _row(db, "a:ProfitLoss", statement="income")
    assert r.find_existing(CIK, "income", "a:NetIncomeLoss") is None
