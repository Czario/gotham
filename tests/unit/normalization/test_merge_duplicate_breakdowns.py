"""Company-stage merge of one breakdown stored under two axes (D-193)."""

import mongomock
from bson import ObjectId

from gotham.application.normalization.duplicate_breakdowns import (
    merge_duplicate_breakdowns,
)

CIK = "0000000001"


def _setup():
    db = mongomock.MongoClient()["d"]
    parent = ObjectId()
    ids = []
    for axis, path, vals in (
        ("StatementBusinessSegmentsAxis", "1.1", {2022: 10.0}),
        ("ClientTypeAxis", "1.2", {2022: 10.0, 2023: 12.0}),
    ):
        cid = ObjectId()
        ids.append(cid)
        db.normalized_concepts_annual.insert_one(
            {
                "_id": cid,
                "cik": CIK,
                "statement_type": "income",
                "concept": "x:AMember",
                "dimension_concept": True,
                "concept_id": parent,
                "path": path,
                "dimensions": {
                    "ConsolidationItemsAxis": "OperatingSegmentsMember",
                    axis: "x:AMember",
                },
            }
        )
        for fy, v in vals.items():
            db.concept_values_annual.insert_one(
                {"concept_id": cid, "value": v, "reporting_period": {"fiscal_year": fy}}
            )
    return db, ids


def test_duplicate_rows_are_merged_and_no_value_is_lost():
    db, (first, second) = _setup()
    stats = merge_duplicate_breakdowns(db, CIK)
    assert stats["rows_merged"] == 1
    left = list(db.normalized_concepts_annual.find({}))
    assert [d["_id"] for d in left] == [second]  # the fuller row stays
    years = sorted(
        v["reporting_period"]["fiscal_year"]
        for v in db.concept_values_annual.find({"concept_id": second})
    )
    assert years == [2022, 2023]
    assert db.concept_values_annual.count_documents({"concept_id": first}) == 0
