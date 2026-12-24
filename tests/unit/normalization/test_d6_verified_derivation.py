"""A derived value is stored with a ``derived`` record naming its inputs, and
verification never stops a calculation (D-224)."""

from __future__ import annotations

from bson import ObjectId

from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from gotham.domain.statements.derivation import (
    derivation,
    evidence_of,
    is_derivation,
)
from tests.unit.normalization.test_quarterly_cashflow_deaccumulation import (
    _make_cf_stmt,
    _seed_db_row,
    qcom_setup,  # noqa: F401  (fixture)
)
from tests.unit.test_q4_calculator import _FakeColl

# ── the rule ────────────────────────────────────────────────────────────────


def test_evidence_of_describes_where_any_value_came_from():
    assert evidence_of({"sec_html_sign": {"fact_id": "f1"}}) == {"fact_id": "f1"}
    assert evidence_of({"value": 1}) == {"reported": True}
    assert evidence_of({"sign_info": {"instant": True}})["instant"] is True
    assert evidence_of(None) is None
    rec = {"method": "m", "inputs": [{"evidence": {"fact_id": "f1"}}]}
    assert evidence_of({"derived": rec}) == {"derived": rec}


def test_a_derivation_is_never_refused():
    bare = {"value": 1, "evidence": evidence_of({"value": 1})}
    assert derivation("m", [bare]) == {"method": "m", "inputs": [bare]}
    assert is_derivation(derivation("m", [bare]))
    assert not is_derivation({"method": "m", "inputs": []})


# ── de-accumulation ─────────────────────────────────────────────────────────


def test_quarter_is_derived_from_inputs_with_no_verification(qcom_setup):  # noqa: F811
    service, values_col, op_cf_id, capex_id = qcom_setup
    cik = "0000804328"
    stmts = [
        _make_cf_stmt(cik, 2026, 1, "2025-12-28", 4965000000, -549000000),
        _make_cf_stmt(cik, 2026, 2, "2026-03-29", 7414000000, -1082000000),
    ]
    del stmts[1]["data"][0]["sec_html_sign"]
    service.process_company_from_statements(cik, stmts)

    def q(cid, n):
        return values_col.find_one({"concept_id": cid, "reporting_period.quarter": n})

    assert q(op_cf_id, 2)["value"] == 2449000000.0
    q2_capex = q(capex_id, 2)
    assert q2_capex["value"] == -533000000.0
    rec = q2_capex["derived"]
    assert rec["method"] == "quarter_from_ytd"
    assert [i["role"] for i in rec["inputs"]] == ["q2_ytd", "q1"]
    assert rec["inputs"][0]["evidence"] == {"fact_id": "capex-2026-2"}
    assert rec["inputs"][1]["evidence"] == {"fact_id": "capex-2026-1"}
    assert q(op_cf_id, 1)["derived"]["method"] == "as_reported"


def test_db_rows_without_verification_are_still_used(qcom_setup):  # noqa: F811
    service, values_col, op_cf_id, _ = qcom_setup
    cik = "0000804328"
    _seed_db_row(
        values_col, cik, op_cf_id, 2026, 1, "2025-12-28", 4965000000, verified=False
    )
    _seed_db_row(values_col, cik, op_cf_id, 2026, 2, "2026-03-29", 7414000000)
    service.deaccumulate_company_cashflow_in_db(cik)
    q2 = values_col.find_one({"concept_id": op_cf_id, "reporting_period.quarter": 2})
    assert q2["value"] == 2449000000.0 and q2["calculated"] is True


# ── Q4 = annual − Q1 − Q2 − Q3 ──────────────────────────────────────────────


def _q4_db(q_signed=(True, True, True), annual_signed=True):
    db = {
        "normalized_concepts_annual": _FakeColl(),
        "normalized_concepts_quarterly": _FakeColl(),
        "concept_values_annual": _FakeColl(),
        "concept_values_quarterly": _FakeColl(),
        "stock_splits": _FakeColl(),
    }
    cik = "0000745732"
    a_id, q_id = ObjectId(), ObjectId()
    base = {
        "cik": cik,
        "statement_type": "income",
        "concept": "us-gaap:Revenues",
        "line_id": "ln_rev",
    }
    db["normalized_concepts_annual"].insert_one({"_id": a_id, **base})
    db["normalized_concepts_quarterly"].insert_one({"_id": q_id, **base})
    annual = {
        "cik": cik,
        "statement_type": "income",
        "concept_id": a_id,
        "value": 1000.0,
        "dimension_value": False,
        "reporting_period": {"fiscal_year": 2025, "period_date": "2026-01-31"},
    }
    if annual_signed:
        annual["sec_html_sign"] = {"fact_id": "fy"}
    db["concept_values_annual"].insert_one(annual)
    for n, (val, signed) in enumerate(
        zip((200.0, 250.0, 260.0), q_signed, strict=True), 1
    ):
        row = {
            "cik": cik,
            "statement_type": "income",
            "concept_id": q_id,
            "value": val,
            "dimension_value": False,
            "reporting_period": {"fiscal_year": 2025, "quarter": n},
        }
        if signed:
            row["sec_html_sign"] = {"fact_id": f"q{n}"}
        db["concept_values_quarterly"].insert_one(row)
    return db, cik


def test_q4_is_written_with_its_inputs_when_all_are_verified():
    db, cik = _q4_db()
    assert auto_calculate_q4_for_fiscal_year(db, cik, 2025) == {"income": 1}
    q4 = db["concept_values_quarterly"].find_one({"reporting_period.quarter": 4})
    assert q4["value"] == 290.0
    assert q4["sec_html_sign"] is None
    rec = q4["derived"]
    assert rec["method"] == "q4_from_annual"
    assert [i["evidence"] for i in rec["inputs"]] == [
        {"fact_id": "fy"},
        {"fact_id": "q1"},
        {"fact_id": "q2"},
        {"fact_id": "q3"},
    ]


def test_q4_is_calculated_from_inputs_with_no_verification():
    db, cik = _q4_db((True, False, True), False)
    assert auto_calculate_q4_for_fiscal_year(db, cik, 2025) == {"income": 1}
    q4 = db["concept_values_quarterly"].find_one({"reporting_period.quarter": 4})
    assert q4["value"] == 290.0
