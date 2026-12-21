"""Stored side of the coverage check, on a mongomock database (D-189)."""

import mongomock
from bson import ObjectId

from gotham.application.filings.coverage import coverage_lines, missing_for_filing

CIK, ACC = "0001", "0001-24-000001"


def _db(stored_member, value=5.0):
    db = mongomock.MongoClient()["d"]
    parent = ObjectId()
    db.normalized_concepts_annual.insert_one(
        {
            "_id": parent,
            "cik": CIK,
            "statement_type": "income",
            "concept": "us-gaap:Revenues",
            "path": "001",
            "dimension_concept": False,
        }
    )
    row = ObjectId()
    db.normalized_concepts_annual.insert_one(
        {
            "_id": row,
            "cik": CIK,
            "concept": stored_member,
            "path": "001.001",
            "statement_type": "income",
            "dimension_concept": True,
        }
    )
    db.concept_values_annual.insert_one(
        {
            "concept_id": row,
            "cik": CIK,
            "accession_number": ACC,
            "value": value,
            "reporting_period": {"period_date": "2024-12-31"},
        }
    )
    return db


DOCS = [
    {
        "statement_type": "income",
        "data": [
            {
                "concept": "us-gaap:Revenues",
                "dimensional_facts": [
                    {
                        "dimensions": {
                            "StatementBusinessSegmentsAxis": "acme:GovernmentMember"
                        },
                        "value": 5.0,
                        "period": "2024-01-01 00:00:00 to 2025-01-01 00:00:00",
                        "concept_name": "us-gaap:Revenues",
                    }
                ],
            }
        ],
    }
]


def test_nothing_is_reported_when_the_member_is_stored():
    total, missing = missing_for_filing(_db("acme:GovernmentMember"), CIK, ACC, DOCS)
    assert (total, missing) == (1, []) and coverage_lines(total, missing) == []


def test_a_missing_member_gives_a_readable_line():
    total, missing = missing_for_filing(_db("acme:CommercialMember"), CIK, ACC, DOCS)
    lines = coverage_lines(total, missing)
    assert total == 1 and len(missing) == 1
    assert "1 of 1" in lines[0] and "GovernmentMember" in lines[1]


def test_a_different_stored_value_is_reported_with_both_numbers():
    total, missing = missing_for_filing(
        _db("acme:GovernmentMember", value=9.0), CIK, ACC, DOCS
    )
    lines = coverage_lines(total, missing)
    assert "with a different value" in lines[0] and "stored 9" in lines[1]
