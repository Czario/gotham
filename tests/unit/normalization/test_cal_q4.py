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


def _concept(db, cadence, concept, label, parent="us-gaap:Revenues", line_id=None):
    cid = ObjectId()
    db[f"normalized_concepts_{cadence}"].insert_one(
        {
            "_id": cid,
            "cik": CIK,
            "statement_type": "income",
            "concept": concept,
            "label": label,
            "parent_concept": parent,
            "line_id": line_id or f"ln_{concept}",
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


def test_a_line_with_another_tag_in_the_10q_is_matched_by_line_id():
    db = mongomock.MongoClient().db
    a = _concept(db, "annual", "us-gaap:Revenues", "Total revenues", line_id="ln_rev")
    q = _concept(
        db,
        "quarterly",
        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        "Net sales",
        line_id="ln_rev",
    )
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    assert _q4(db, q) == 25


def test_different_line_ids_do_not_cross_match_when_claimed_by_another_annual_row():
    db = mongomock.MongoClient().db
    a = _concept(
        db, "annual", "x:A", "Other", parent="us-gaap:Revenues", line_id="ln_a"
    )
    b = _concept(
        db, "annual", "x:B", "Other", parent="us-gaap:OperatingExpenses", line_id="ln_b"
    )
    q = _concept(
        db, "quarterly", "x:A", "Other", parent="us-gaap:Revenues", line_id="ln_b"
    )
    _value(db, "annual", a, 100)
    _value(db, "annual", b, 50)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    # q (ln_b) matches b (ln_b -> 50 - 75 = -25), never a (ln_a -> 100 - 75 = 25)
    assert _q4(db, q) == -25.0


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


def test_replace_deletes_legacy_calculated_q4_flagged_earning_data_on_10q():
    db, q = _db_same_tag()
    # Legacy pre-fix Q4 row: wrongly marked earning_data=True on a 10-Q with calc note
    db["concept_values_quarterly"].insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept_id": q,
            "form_type": "10-Q",
            "value": 100.0,
            "earning_data": True,
            "reporting_period": {
                "fiscal_year": FY,
                "quarter": 4,
                "note": "Q4 calculated from annual 10-K minus Q1-Q3",
            },
        }
    )
    res = calculate_q4_for_company(db, CIK, mode="replace", statement_types=["income"])
    assert res["deleted"] == 1
    assert _q4(db, q) == 25.0


def test_matches_by_line_id_first_even_when_tag_and_label_differ():
    db = mongomock.MongoClient().db
    a = _concept(db, "annual", "x:AnnualTag", "Total sales")
    q = _concept(db, "quarterly", "x:QuarterlyTag", "Net revenue")
    db["normalized_concepts_annual"].update_one(
        {"_id": a}, {"$set": {"line_id": "ln_rev"}}
    )
    db["normalized_concepts_quarterly"].update_one(
        {"_id": q}, {"$set": {"line_id": "ln_rev"}}
    )
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    assert _q4(db, q) == 25.0


def test_skips_sign_flip_mismatch_and_rate_concepts():
    db = mongomock.MongoClient().db
    # Opposite-sign Q1-Q3 vs Annual -> must not write inflated Q4
    a_int = _concept(
        db, "annual", "us-gaap:InterestExpenseNonoperating", "Interest expense"
    )
    q_int = _concept(
        db, "quarterly", "us-gaap:InterestExpenseNonoperating", "Interest expense"
    )
    _value(db, "annual", a_int, 1000)
    for n, v in ((1, -100), (2, -200), (3, -300)):
        _value(db, "quarterly", q_int, v, n)

    # Margin/rate concept -> must not subtract percentages
    a_m = _concept(db, "annual", "system:OperatingMargin", "Operating Margin")
    q_m = _concept(db, "quarterly", "system:OperatingMargin", "Operating Margin")
    _value(db, "annual", a_m, 15.0)
    for n, v in ((1, 14.0), (2, 15.0), (3, 16.0)):
        _value(db, "quarterly", q_m, v, n)

    auto_calculate_q4_for_fiscal_year(db, CIK, FY, statement_types=["income"])
    assert _q4(db, q_int) is None
    assert _q4(db, q_m) is None
