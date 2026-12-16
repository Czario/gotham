from datetime import UTC, datetime, timedelta

import mongomock
from bson import ObjectId
from pymongo import DeleteMany, UpdateOne

from gotham.infrastructure.storage.mongo.client import create_mongo_client
from gotham.infrastructure.storage.mongo.freeze_guard import GuardedWrites

CIK = "0000000001"


class _Guarded(GuardedWrites, mongomock.collection.Collection):
    pass


def _guarded(db, name):
    collection = db[name]
    collection.__class__ = _Guarded
    return collection


def _value(quarter, value=1):
    return {
        "cik": CIK,
        "statement_type": "income",
        "reporting_period": {"fiscal_year": 2026, "quarter": quarter},
        "value": value,
    }


def _setup(freeze=True):
    db = mongomock.MongoClient()["test"]
    db["concept_values_quarterly"].insert_one(_value(1))
    if freeze:
        db["freeze_states"].insert_one(
            {
                "scope": {"level": "stock", "cik": CIK},
                "createdAt": datetime.now(UTC).replace(tzinfo=None)
                + timedelta(seconds=1),
                "periods": [
                    {
                        "statementType": "income",
                        "periodType": "quarterly",
                        "fiscalYear": 2026,
                        "quarter": 1,
                    }
                ],
            }
        )
    return db, _guarded(db, "concept_values_quarterly")


def _stored(db):
    return sorted(
        (d["reporting_period"]["quarter"], d["value"])
        for d in db["concept_values_quarterly"].find()
    )


def test_frozen_period_cannot_be_changed_deleted_or_added_to():
    db, values = _setup()
    query = {"cik": CIK, "reporting_period.quarter": 1}

    assert values.update_one(query, {"$set": {"value": 9}}).modified_count == 0
    assert (
        values.update_one(query, {"$set": {"value": 9}}, upsert=True).upserted_id
        is None
    )
    assert values.delete_many({"cik": CIK}).deleted_count == 0
    values.insert_one(_value(1, value=9))
    values.replace_one(query, _value(1, value=9))

    assert _stored(db) == [(1, 1)]


def test_new_period_is_written_and_stays_editable():
    db, values = _setup()
    result = values.insert_many([_value(1, value=9), _value(2)])
    assert len(result.inserted_ids) == 2

    values.update_many({"cik": CIK}, {"$set": {"value": 5}})

    assert _stored(db) == [(1, 1), (2, 5)]


def test_upsert_creates_a_new_period():
    db, values = _setup()
    values.update_one(
        {
            "cik": CIK,
            "reporting_period.fiscal_year": 2026,
            "reporting_period.quarter": 2,
        },
        {"$set": {"statement_type": "income", "value": 3}},
        upsert=True,
    )
    assert _stored(db) == [(1, 1), (2, 3)]


def test_bulk_write_applies_only_the_unfrozen_operations():
    db, values = _setup()
    db["concept_values_quarterly"].insert_one(_value(2))

    values.bulk_write(
        [
            UpdateOne({"reporting_period.quarter": 1}, {"$set": {"value": 9}}),
            DeleteMany({"cik": CIK}),
        ]
    )

    assert _stored(db) == [(1, 1)]


def test_without_a_freeze_writes_are_unchanged():
    db, values = _setup(freeze=False)
    values.update_one({"cik": CIK}, {"$set": {"value": 7}})
    assert _stored(db) == [(1, 7)]


def test_rows_frozen_except_for_new_aliases_and_new_rows():
    db, _ = _setup()
    row_id = ObjectId.from_datetime(datetime(2026, 1, 1, tzinfo=UTC))
    db["normalized_concepts_quarterly"].insert_one(
        {"_id": row_id, "cik": CIK, "statement_type": "income", "label": "Revenue"}
    )
    rows = _guarded(db, "normalized_concepts_quarterly")

    rows.update_one({"_id": row_id}, {"$set": {"label": "Sales"}})
    rows.delete_one({"_id": row_id})
    rows.update_one({"_id": row_id}, {"$addToSet": {"aliases": "us-gaap:Sales"}})
    rows.insert_one({"cik": CIK, "statement_type": "income", "label": "New line"})

    stored = db["normalized_concepts_quarterly"].find_one({"_id": row_id})
    assert stored["label"] == "Revenue"
    assert stored["aliases"] == ["us-gaap:Sales"]
    assert db["normalized_concepts_quarterly"].count_documents({}) == 2


def test_real_clients_hand_out_guarded_collections():
    client = create_mongo_client("mongodb://localhost:1/?connect=false")
    try:
        database = client["normalize_data"]
        assert isinstance(database["concept_values_annual"], GuardedWrites)
        assert isinstance(database.guidance_values, GuardedWrites)
        assert not isinstance(database["companies"], GuardedWrites)
    finally:
        client.close()
