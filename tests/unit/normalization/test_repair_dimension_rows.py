"""repair_dimension_rows: drop disclosure rows, merge same-meaning members (D-187)."""

import mongomock
from bson import ObjectId

from gotham.interface.scripts.normalization.repair_dimension_rows import repair

CIK = "0001321655"


def _setup():
    db = mongomock.MongoClient()["d"]
    parent = ObjectId()

    def row(concept, dims, seg, path):
        cid = ObjectId()
        db.normalized_concepts_annual.insert_one(
            {
                "_id": cid,
                "cik": CIK,
                "statement_type": "income",
                "concept": concept,
                "dimension_concept": True,
                "concept_id": parent,
                "segment_type": seg,
                "parent_header": "h",
                "dimensions": dims,
                "path": path,
            }
        )
        return cid

    def val(cid, fy, v):
        db.concept_values_annual.insert_one(
            {"concept_id": cid, "value": v, "reporting_period": {"fiscal_year": fy}}
        )

    wrapper = {"ConsolidationItemsAxis": "OperatingSegmentsMember"}
    gov = row(
        "acme:SoftwareSegmentMember",
        {**wrapper, "StatementBusinessSegmentsAxis": "acme:SoftwareSegmentMember"},
        "business_segment",
        "1.1",
    )
    val(gov, 2022, 10.0)
    stray = row(
        "acme:SoftwareMember",
        {**wrapper, "StatementBusinessSegmentsAxis": "acme:SoftwareMember"},
        "business_segment",
        "1.2",
    )
    val(stray, 2021, 5.0)
    val(stray, 2022, 99.0)
    risk = row(
        "us-gaap:GeographicConcentrationRiskMember",
        {"ConcentrationRiskByTypeAxis": "GeographicConcentrationRiskMember"},
        "x",
        "1.3",
    )
    val(risk, 2022, 1000.0)
    return db, gov, stray, risk


def test_dry_run_writes_nothing():
    db, *_ = _setup()
    stats = repair(db, cik=CIK)
    assert stats["disclosure_rows"] == 1 and stats["merged_rows"] == 1
    assert db.normalized_concepts_annual.count_documents({}) == 3


def test_apply_merges_missing_periods_only_and_drops_disclosure_rows():
    db, gov, stray, risk = _setup()
    repair(db, cik=CIK, apply=True)
    assert db.normalized_concepts_annual.count_documents({}) == 1
    vals = {
        v["reporting_period"]["fiscal_year"]: v["value"]
        for v in db.concept_values_annual.find({"concept_id": gov})
    }
    assert vals == {2021: 5.0, 2022: 10.0}  # the kept row's 2022 value wins
    assert (
        db.concept_values_annual.count_documents({"concept_id": {"$in": [stray, risk]}})
        == 0
    )
