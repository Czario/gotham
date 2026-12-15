"""Company stage: one sign convention per income line (D-218)."""

import mongomock
from bson import ObjectId

from gotham.application.filings.steps.company import make_align_signs_node
from gotham.application.normalization.sign_alignment import align_sign_conventions

CIK = "0000000001"


def _db(statement_type="income"):
    db = mongomock.MongoClient()["d"]
    rows = {}
    for kind in ("annual", "quarterly"):
        rows[kind] = ObjectId()
        db[f"normalized_concepts_{kind}"].insert_one(
            {
                "_id": rows[kind],
                "cik": CIK,
                "statement_type": statement_type,
                "concept": "x:Tax",
                "label": "Provision for taxes",
                "parent_concept": None,
            }
        )

    def add(kind, value, year, quarter, reversed_):
        period = {
            "fiscal_year": year,
            "period_date": f"{year}-{(quarter or 4) * 3:02d}-28",
        }
        if quarter:
            period["quarter"] = quarter
        db[f"concept_values_{kind}"].insert_one(
            {
                "cik": CIK,
                "statement_type": statement_type,
                "concept_id": rows[kind],
                "value": value,
                "dimension_value": False,
                "reporting_period": period,
                "sec_html_sign": {"fact_id": f"{year}{quarter}", "reversed": reversed_},
            }
        )

    add("annual", 100.0, 2012, None, False)
    add("quarterly", 20.0, 2012, 1, False)
    add("quarterly", -30.0, 2012, 2, True)
    add("quarterly", 10.0, 2012, 3, False)
    return db, rows


def _values(db):
    return {
        v["reporting_period"]["quarter"]: v["value"]
        for v in db.concept_values_quarterly.find({})
    }


def test_the_odd_quarter_is_aligned_and_q4_follows():
    db, _ = _db()
    assert align_sign_conventions(db, CIK) == {"values_aligned": 1, "years": [2012]}
    assert _values(db) == {1: 20.0, 2: 30.0, 3: 10.0, 4: 40.0}
    assert align_sign_conventions(db, CIK)["values_aligned"] == 0


def test_cash_flow_signs_are_never_touched():
    db, _ = _db("cashflow")
    assert align_sign_conventions(db, CIK)["values_aligned"] == 0


def test_the_step_never_fails_the_company():
    assert make_align_signs_node(None)({"cik": CIK})["status"]
    out = make_align_signs_node(object())({"cik": CIK})
    assert "error" in out["sign_alignment"]
    db, _ = _db()
    assert (
        make_align_signs_node(db)({"cik": CIK})["sign_alignment"]["values_aligned"] == 1
    )
