"""D6 (D-134): a derived value is written only when every input passed the
SEC gate, and is stored with a ``derived`` record naming those inputs."""

from __future__ import annotations

import pytest
from bson import ObjectId

from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from gotham.domain.statements.derivation import (
    derivation,
    evidence_of,
    is_verified_derivation,
)
from gotham.infrastructure.verification.sec_html_gate import SignVerificationError
from tests.unit.normalization.test_quarterly_cashflow_deaccumulation import (
    _make_cf_stmt,
    _seed_db_row,
    qcom_setup,  # noqa: F401  (fixture)
)
from tests.unit.test_q4_calculator import _FakeColl

# ── the rule ────────────────────────────────────────────────────────────────


def test_evidence_of_reads_the_gate_sign_or_a_verified_derivation():
    assert evidence_of({"sec_html_sign": {"fact_id": "f1"}}) == {"fact_id": "f1"}
    assert evidence_of({"sec_html_sign": {"fact_id": ""}}) is None
    assert evidence_of({"value": 1}) is None
    assert evidence_of(None) is None
    rec = {"method": "m", "inputs": [{"evidence": {"fact_id": "f1"}}]}
    assert evidence_of({"derived": rec}) == {"derived": rec}
    assert evidence_of({"derived": {"method": "m", "inputs": []}}) is None


def test_derivation_needs_every_input_verified_also_when_nested():
    good = {"evidence": {"fact_id": "a"}}
    assert derivation("m", [good, good]) == {"method": "m", "inputs": [good, good]}
    assert derivation("m", [good, {"evidence": None}]) is None
    assert derivation("m", []) is None
    inner = derivation("inner", [good])
    assert derivation("outer", [{"evidence": {"derived": inner}}]) is not None
    bad_inner = {"method": "inner", "inputs": [{"evidence": None}]}
    assert not is_verified_derivation(
        {"method": "outer", "inputs": [{"evidence": {"derived": bad_inner}}]}
    )


# ── de-accumulation ─────────────────────────────────────────────────────────


def test_deaccumulated_quarter_is_withheld_when_one_input_is_unverified(qcom_setup):  # noqa: F811
    service, values_col, op_cf_id, capex_id = qcom_setup
    cik = "0000804328"
    stmts = [
        _make_cf_stmt(cik, 2026, 1, "2025-12-28", 4965000000, -549000000),
        _make_cf_stmt(cik, 2026, 2, "2026-03-29", 7414000000, -1082000000),
    ]
    # the Q2 operating-cash-flow YTD value did not pass the gate
    del stmts[1]["data"][0]["sec_html_sign"]
    service.process_company_from_statements(cik, stmts)

    def q(cid, n):
        return values_col.find_one({"concept_id": cid, "reporting_period.quarter": n})

    assert q(op_cf_id, 2) is None  # withheld
    q2_capex = q(capex_id, 2)
    assert q2_capex["value"] == -533000000.0
    rec = q2_capex["derived"]
    assert rec["method"] == "quarter_from_ytd"
    assert [i["role"] for i in rec["inputs"]] == ["q2_ytd", "q1"]
    assert rec["inputs"][0]["evidence"] == {"fact_id": "capex-2026-2"}
    assert rec["inputs"][1]["evidence"] == {"fact_id": "capex-2026-1"}
    assert q(op_cf_id, 1)["derived"]["method"] == "as_reported"


def test_db_rows_without_evidence_stop_the_derivation(qcom_setup):  # noqa: F811
    service, values_col, op_cf_id, _ = qcom_setup
    cik = "0000804328"
    _seed_db_row(
        values_col,
        cik,
        op_cf_id,
        2026,
        1,
        "2025-12-28",
        4965000000,
        verified=False,
    )
    _seed_db_row(values_col, cik, op_cf_id, 2026, 2, "2026-03-29", 7414000000)
    service.deaccumulate_company_cashflow_in_db(cik)
    q2 = values_col.find_one({"concept_id": op_cf_id, "reporting_period.quarter": 2})
    assert q2["value"] == 7414000000.0 and q2["calculated"] is False
    assert "derived" not in q2


# ── Q4 = annual − Q1 − Q2 − Q3 ──────────────────────────────────────────────


def _q4_db(q_signed=(True, True, True), annual_signed=True):
    db = {
        "normalized_concepts_annual": _FakeColl(),
        "normalized_concepts_quarterly": _FakeColl(),
        "concept_values_annual": _FakeColl(),
        "concept_values_quarterly": _FakeColl(),
    }
    cik = "0000745732"
    a_id, q_id = ObjectId(), ObjectId()
    base = {"cik": cik, "statement_type": "income", "concept": "us-gaap:Revenues"}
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


@pytest.mark.parametrize(
    ("q_signed", "annual_signed"),
    [((True, False, True), True), ((True, True, True), False)],
    ids=["q2-unverified", "annual-unverified"],
)
def test_q4_is_withheld_when_any_input_is_unverified(q_signed, annual_signed):
    db, cik = _q4_db(q_signed, annual_signed)
    with pytest.raises(SignVerificationError, match="Derived Q4"):
        auto_calculate_q4_for_fiscal_year(db, cik, 2025)
    assert (
        db["concept_values_quarterly"].find_one({"reporting_period.quarter": 4}) is None
    )
