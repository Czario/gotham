"""Integration: earnings value writes against a REAL MongoDB.

mongomock does not support ``UpdateOne(sort=...)`` (pymongo 4.13), so the write
path is exercised against a containerized Mongo.  These pin CURRENT behavior,
including the destructive replace and stale-sweep semantics (KB-5).
"""

from __future__ import annotations

from datetime import date

import pytest
from bson import ObjectId

pytestmark = [pytest.mark.requires_docker, pytest.mark.slow]

CIK = "0000000001"


@pytest.fixture
def ea_db(real_mongo, monkeypatch):
    from gotham.infrastructure.storage.mongo import earnings_values as normalize

    client, db = real_mongo
    monkeypatch.setattr(normalize, "_client", client)
    monkeypatch.setattr(normalize, "_NORMALIZE_DB", db.name)
    return db


def _q1():
    from gotham.application.earnings.agents.period import DetectedPeriod

    return DetectedPeriod(
        "quarterly", date(2024, 3, 31), 1, "three months ended March 31, 2024", 2024
    )


def _seed(db):
    official, stale_8k = ObjectId(), ObjectId()
    base = {
        "cik": CIK,
        "statement_type": "income",
        "reporting_period": {"fiscal_year": 2024, "quarter": 1},
    }
    db.concept_values_quarterly.insert_many(
        [
            {
                **base,
                "concept_id": official,
                "value": 1.0,
                "form_type": "10-Q",
                "earning_data": False,
            },
            {
                **base,
                "concept_id": stale_8k,
                "value": 2.0,
                "form_type": "8-K",
                "earning_data": True,
            },
        ]
    )
    return official, stale_8k


def _upsert(values: dict, hard_replace: bool):
    from gotham.infrastructure.storage.mongo.earnings_values import (
        upsert_concept_values,
    )

    return upsert_concept_values(
        cik=CIK,
        company_name="Test",
        concept_metrics=values,
        period=_q1(),
        value_metadata_by_id={k: {"currency": "USD"} for k in values},
        accession_number="0000000001-24-000001",
        source_form_type="8-K",
        hard_replace=hard_replace,
    )


def _ids(db):
    return {d["concept_id"] for d in db.concept_values_quarterly.find()}


def test_kb5_hard_replace_deletes_official_rows(ea_db):
    official, stale = _seed(ea_db)
    new = str(ObjectId())
    _upsert({new: 5.0}, hard_replace=True)
    assert _ids(ea_db) == {ObjectId(new)}  # official 10-Q row deleted too


def test_kb5_default_upsert_keeps_official_but_sweeps_unwritten_8k_rows(ea_db):
    official, stale = _seed(ea_db)
    new = str(ObjectId())
    _upsert({new: 5.0}, hard_replace=False)
    assert _ids(ea_db) == {official, ObjectId(new)}


def test_upsert_is_idempotent(ea_db):
    cid = str(ObjectId())
    _upsert({cid: 5.0}, hard_replace=False)
    _upsert({cid: 5.0}, hard_replace=False)
    docs = list(ea_db.concept_values_quarterly.find())
    assert len(docs) == 1
    doc = docs[0]
    assert doc["value"] == 5.0
    assert doc["earning_data"] is True
    assert doc["currency"] == "USD"
    assert doc["form_type"] == "8-K"
    assert doc["reporting_period"]["fiscal_year"] == 2024


def test_value_without_confirmed_currency_is_skipped(ea_db):
    from gotham.infrastructure.storage.mongo.earnings_values import (
        upsert_concept_values,
    )

    cid = str(ObjectId())
    n = upsert_concept_values(
        cik=CIK,
        company_name="Test",
        concept_metrics={cid: 1.0},
        period=_q1(),
        value_metadata_by_id={cid: {"currency": "dollars"}},
    )
    assert n == 0
    assert ea_db.concept_values_quarterly.count_documents({}) == 0


def test_invalid_concept_id_is_skipped(ea_db):
    n = _upsert({"not-an-objectid": 1.0}, hard_replace=False)
    assert n == 0
