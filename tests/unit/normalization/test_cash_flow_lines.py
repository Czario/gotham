"""Cash balances, derived cash flow lines and lines first reported mid-year."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import mongomock

from gotham.application.normalization.quarterly import (
    PeriodBasedFinancialCalculationService,
    PeriodData,
)
from gotham.application.normalization.service_values import ValueWriteMixin
from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from gotham.application.xbrl_ingest.cash_flow_lines import (
    BEGINNING_BALANCE,
    FREE_CASH_FLOW,
    add_cash_flow_lines,
)
from gotham.domain.statements.derivation import is_balance
from gotham.infrastructure.verification.sec_html_gate import SecHtmlSignVerifier

CASH = "us-gaap:CashCashEquivalentsRestrictedCash"
CHANGE = "us-gaap:CashCashEquivalentsRestrictedCashPeriodIncreaseDecrease"
OCF = "us-gaap:NetCashProvidedByUsedInOperatingActivities"
CAPEX = "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"


def _sign(fact: str, **extra) -> dict:
    return {"sec_html_sign": {"fact_id": fact, **extra}}


def _period(quarter: int, values: dict, instants: tuple = ()) -> PeriodData:
    day = f"2026-0{quarter * 3}-28"
    keys = {f"{c}_{day}": v for c, v in values.items()}
    return PeriodData(
        fiscal_year=2026,
        period_date=day,
        form_type="10-Q",
        filing_id=None,
        statement_id=None,
        reporting_period={"quarter": quarter, "period_date": day},
        values=keys,
        is_calculated=False,
        evidence={
            k: {
                "fact_id": k,
                **({"instant": True} if k.split("_")[0] in instants else {}),
            }
            for k in keys
        },
    )


def _quarter(periods: list, quarter: int) -> dict:
    service = PeriodBasedFinancialCalculationService.__new__(
        PeriodBasedFinancialCalculationService
    )
    out = service._deaccumulate_periods(periods)
    period = next(p for p in out if p.reporting_period["quarter"] == quarter)
    return {k.split("_")[0]: (v, period.evidence[k]) for k, v in period.values.items()}


def test_a_balance_is_never_subtracted():
    periods = [_period(q, {CASH: 100.0 * q}, (CASH,)) for q in (1, 2, 3)]
    for quarter in (2, 3):
        value, evidence = _quarter(periods, quarter)[CASH]
        assert value == 100.0 * quarter
        assert is_balance(evidence)


def test_a_line_first_reported_in_q3_counts_earlier_quarters_as_zero():
    periods = [
        _period(1, {OCF: 10.0}),
        _period(2, {OCF: 25.0}),
        _period(3, {OCF: 45.0, CAPEX: -7.0}),
    ]
    value, evidence = _quarter(periods, 3)[CAPEX]
    assert value == -7.0
    inputs = evidence["derived"]["inputs"]
    assert [i["evidence"].get("not_reported") for i in inputs[1:]] == [True, True]


def test_beginning_balance_and_free_cash_flow_are_stored():
    db = mongomock.MongoClient()["t"]
    rows = {
        CASH: (45.0, True),
        CHANGE: (9.0, False),
        OCF: (53.0, False),
        CAPEX: (-2.0, False),
    }
    for name, (value, instant) in rows.items():
        cid = db.concepts.insert_one(
            {"cik": "1", "statement_type": "cashflow", "concept": name, "path": "004"}
        ).inserted_id
        db.values.insert_one(
            {
                "cik": "1",
                "statement_type": "cashflow",
                "concept_id": cid,
                "value": value,
                "dimension_value": False,
                "reporting_period": {"fiscal_year": 2026, "quarter": 1},
                **_sign(name, **({"instant": True} if instant else {})),
            }
        )
    for _ in range(2):  # a rerun writes nothing twice
        add_cash_flow_lines(db.values, db.concepts, "1", 2026, 1)

    stored = {
        db.concepts.find_one({"_id": v["concept_id"]})["concept"]: v["value"]
        for v in db.values.find({"derived": {"$exists": True}})
    }
    assert stored == {BEGINNING_BALANCE: 36.0, FREE_CASH_FLOW: 51.0}
    assert db.values.count_documents({}) == 6


def test_a_segment_stores_year_to_date_less_the_stored_quarters():
    values = mongomock.MongoClient()["t"]["values"]
    period = {"cik": "1", "statement_type": "cashflow"}
    values.insert_one(
        {
            **period,
            "concept_id": "seg",
            "value": 4.0,
            "reporting_period": {"fiscal_year": 2026, "quarter": 1},
            **_sign("q1"),
        }
    )
    service = ValueWriteMixin.__new__(ValueWriteMixin)
    service._determine_segment_info = lambda _data: ("business", "co:AdsMember")
    service._get_value_repo_by_form_type = MagicMock(
        return_value=SimpleNamespace(collection=values)
    )
    statement = SimpleNamespace(
        company_cik="1",
        statement_type="cashflow",
        reporting_period={"fiscal_year": 2026, "quarter": 2},
    )
    filing = SimpleNamespace(form_type="10-Q", accession_number="a")
    data = {"value": 10.0, **_sign("ytd")}

    service._store_dimensional_quarter("seg", statement, filing, data, 2)
    assert values.find_one({"reporting_period.quarter": 2})["value"] == 6.0

    # Q2 is not stored for another company: nothing can be derived for Q3
    statement.company_cik = "2"
    service._store_dimensional_quarter("seg", statement, filing, data, 3)
    assert values.count_documents({"cik": "2"}) == 0


def test_a_q4_balance_derived_from_the_annual_cell_is_still_a_balance():
    cell = {"fact_id": "f", "instant": True}
    q4 = {"method": "annual_balance", "inputs": [{"evidence": cell}]}
    assert is_balance({"derived": q4})


def test_q4_keeps_the_annual_balance_and_zero_fills_a_missing_quarter():
    db = mongomock.MongoClient()["t"]
    for name in (CASH, CHANGE, OCF, CAPEX):
        for col in ("normalized_concepts_annual", "normalized_concepts_quarterly"):
            db[col].insert_one(
                {
                    "_id": f"{col[-5:]}{name}",
                    "cik": "1",
                    "statement_type": "cashflow",
                    "concept": name,
                    "path": "004",
                    "line_id": f"ln_{name}",
                }
            )
    annual = {
        CASH: (80.0, True),
        CHANGE: (20.0, False),
        OCF: (100.0, False),
        CAPEX: (-9.0, False),
    }
    for name, (value, instant) in annual.items():
        db.concept_values_annual.insert_one(
            {
                "cik": "1",
                "statement_type": "cashflow",
                "concept_id": f"nnual{name}",
                "value": value,
                "reporting_period": {"fiscal_year": 2026},
                **_sign(name, **({"instant": True} if instant else {})),
            }
        )
    # capital spending is reported in no earlier quarter
    for quarter in (1, 2, 3):
        for name, value in ((CHANGE, 5.0), (OCF, 20.0)):
            db.concept_values_quarterly.insert_one(
                {
                    "cik": "1",
                    "statement_type": "cashflow",
                    "concept_id": f"terly{name}",
                    "value": value,
                    "reporting_period": {"fiscal_year": 2026, "quarter": quarter},
                    **_sign(f"{name}{quarter}"),
                }
            )

    auto_calculate_q4_for_fiscal_year(db, "1", 2026, statement_types=("cashflow",))

    names = {d["_id"]: d["concept"] for d in db.normalized_concepts_quarterly.find()}
    q4 = {
        names[v["concept_id"]]: v["value"]
        for v in db.concept_values_quarterly.find({"reporting_period.quarter": 4})
    }
    assert q4 == {
        CASH: 80.0,
        CHANGE: 5.0,
        OCF: 40.0,
        CAPEX: -9.0,
        BEGINNING_BALANCE: 75.0,
        FREE_CASH_FLOW: 31.0,
    }


def test_the_gate_tells_a_year_to_date_context_from_a_quarter():
    context = (
        '<xbrli:context id="{}"><xbrli:period><xbrli:startDate>{}</xbrli:startDate>'
        "<xbrli:endDate>2026-02-26</xbrli:endDate></xbrli:period></xbrli:context>"
    )
    verifier = SecHtmlSignVerifier(
        context.format("q", "2025-11-28") + context.format("ytd", "2025-08-29")
    )
    assert verifier.is_year_to_date("ytd")
    assert not verifier.is_year_to_date("q")
    assert not verifier.is_year_to_date("absent")


def test_a_fiscal_year_gets_only_its_beginning_balance():
    db = mongomock.MongoClient()["t"]
    rows = {CASH: (3579.0, True), CHANGE: (-1715.0, False), OCF: (9.0, False)}
    for name, (value, instant) in rows.items():
        cid = db.concepts.insert_one(
            {
                "cik": "1",
                "statement_type": "cashflow",
                "concept": name,
                "label": "Cash—End of period",
                "path": "004",
            }
        ).inserted_id
        db.values.insert_one(
            {
                "cik": "1",
                "statement_type": "cashflow",
                "concept_id": cid,
                "value": value,
                "dimension_value": False,
                "reporting_period": {"fiscal_year": 2025, "quarter": None},
                **_sign(name, **({"instant": True} if instant else {})),
            }
        )
    add_cash_flow_lines(db.values, db.concepts, "1", 2025, None)

    derived = list(db.values.find({"derived": {"$exists": True}}))
    assert [v["value"] for v in derived] == [5294.0]
    concept = db.concepts.find_one({"_id": derived[0]["concept_id"]})
    assert concept["concept"] == BEGINNING_BALANCE
    assert concept["label"] == "Cash—beginning of period"


def test_the_opening_balance_uses_the_closing_balance_the_change_belongs_to():
    """Cash with and without restricted cash are both stored (D-256)."""
    db = mongomock.MongoClient()["t"]
    plain = "us-gaap:CashAndCashEquivalentsAtCarryingValue"
    total = "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    for name, value, instant in (
        (plain, 8_079.0, True),
        (total, 8_204.0, True),
        (total + "PeriodIncreaseDecreaseIncludingExchangeRateEffect", -905.0, False),
    ):
        row = {"cik": "1", "statement_type": "cashflow", "concept": name, "path": "4"}
        db.values.insert_one(
            {
                "cik": "1",
                "statement_type": "cashflow",
                "concept_id": db.concepts.insert_one(row).inserted_id,
                "value": value,
                "dimension_value": False,
                "reporting_period": {"fiscal_year": 2017},
                **_sign(name, **({"instant": True} if instant else {})),
            }
        )
    add_cash_flow_lines(db.values, db.concepts, "1", 2017, None)
    opening = db.concepts.find_one({"concept": BEGINNING_BALANCE})
    assert db.values.find_one({"concept_id": opening["_id"]})["value"] == 9_109.0
