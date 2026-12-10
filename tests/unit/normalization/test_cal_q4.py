"""--cal-q4 and Q4 label matching (D-207), on made-up numbers."""

from __future__ import annotations

import mongomock
from bson import ObjectId

from gotham.application.xbrl_ingest.q4 import (
    auto_calculate_q4_for_fiscal_year,
    calculate_q4_for_company,
)
from gotham.domain.concepts.labels import line_label_key

CIK = "0000000001"
FY = 2025


def _concept(db, cadence, concept, label, parent="us-gaap:Revenues"):
    cid = ObjectId()
    db[f"normalized_concepts_{cadence}"].insert_one(
        {
            "_id": cid,
            "cik": CIK,
            "statement_type": "income",
            "concept": concept,
            "label": label,
            "parent_concept": parent,
        }
    )
    return cid


def _value(db, cadence, cid, value, quarter=None):
    rp = {"fiscal_year": FY, "period_date": "2025-12-31"}
    if quarter:
        rp = {"fiscal_year": FY, "quarter": quarter}
    db[f"concept_values_{cadence}"].insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept_id": cid,
            "value": float(value),
            "dimension_value": False,
            "sec_html_sign": {"fact_id": f"{cadence}-{cid}-{quarter}"},
            "reporting_period": rp,
        }
    )


def _q4(db, cid):
    row = db["concept_values_quarterly"].find_one(
        {"concept_id": cid, "reporting_period.quarter": 4}
    )
    return row and row["value"]


def _db_same_tag():
    db = mongomock.MongoClient().db
    a = _concept(db, "annual", "us-gaap:Revenues", "Total revenues")
    q = _concept(db, "quarterly", "us-gaap:Revenues", "Total revenues")
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    return db, q


def test_label_key_ignores_note_references():
    assert line_label_key("Property, plant, and equipment, net (Note 5)") == (
        line_label_key("Property, plant, and equipment, net (Note 7)")
    )
    assert line_label_key("Revenues:") == "revenues"


def test_a_line_with_another_tag_in_the_10q_is_matched_by_label():
    db = mongomock.MongoClient().db
    a = _concept(db, "annual", "us-gaap:Revenues", "Total revenues (Note 2)")
    q = _concept(
        db,
        "quarterly",
        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        "Total revenues (Note 3)",
    )
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    assert _q4(db, q) == 25


def test_quarters_stored_under_another_tag_of_the_same_line_are_used():
    db = mongomock.MongoClient().db
    a = _concept(db, "annual", "us-gaap:Revenues", "Total revenues")
    q_new = _concept(db, "quarterly", "us-gaap:Revenues", "Total revenues")
    q_old = _concept(db, "quarterly", "x:SalesRevenueNet", "Total revenues")
    _value(db, "annual", a, 100)
    _value(db, "quarterly", q_old, 20, 1)
    _value(db, "quarterly", q_new, 25, 2)
    _value(db, "quarterly", q_new, 30, 3)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    assert _q4(db, q_new) == 25


def test_same_label_under_another_parent_is_not_the_same_line():
    db = mongomock.MongoClient().db
    a = _concept(db, "annual", "x:A", "Other", parent="us-gaap:Revenues")
    q = _concept(db, "quarterly", "x:B", "Other", parent="us-gaap:OperatingExpenses")
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    assert _q4(db, q) is None


def test_default_keeps_a_stored_q4_upsert_recalculates_replace_rewrites():
    db, q = _db_same_tag()
    _value(db, "quarterly", q, 99, 4)  # stale Q4

    res = calculate_q4_for_company(db, CIK, mode="default", statement_types=["income"])
    assert (res["skipped"], res["inserted"], res["updated"]) == (1, 0, 0)
    assert _q4(db, q) == 99

    res = calculate_q4_for_company(db, CIK, mode="upsert", statement_types=["income"])
    assert res["updated"] == 1 and _q4(db, q) == 25

    res = calculate_q4_for_company(db, CIK, mode="replace", statement_types=["income"])
    assert (res["deleted"], res["inserted"]) == (1, 1) and _q4(db, q) == 25


def test_replace_never_deletes_a_q4_from_an_earnings_release():
    db, q = _db_same_tag()
    db["concept_values_quarterly"].insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept_id": q,
            "value": 26.0,
            "earning_data": True,
            "reporting_period": {"fiscal_year": FY, "quarter": 4},
        }
    )
    res = calculate_q4_for_company(db, CIK, mode="replace", statement_types=["income"])
    assert res["deleted"] == 0


def test_a_period_limits_the_years_and_unknown_years_are_ignored():
    db, q = _db_same_tag()
    res = calculate_q4_for_company(
        db, CIK, fiscal_years=[FY - 1, FY], statement_types=["income"]
    )
    assert res["fiscal_years"] == [FY] and res["inserted"] == 1
    res = calculate_q4_for_company(db, CIK, fiscal_years=[FY + 5])
    assert res["fiscal_years"] == [] and res["inserted"] == 0
