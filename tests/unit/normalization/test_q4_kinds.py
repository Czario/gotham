"""Q4 shares and EPS are not annual minus quarters (D-184), on made-up numbers."""

from __future__ import annotations

from bson import ObjectId

from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from tests.unit.test_q4_calculator import _FakeColl

CIK = "0001321655"
FY = 2025

# concept -> (annual, Q1, Q2, Q3), one fiscal year
LINES = {
    "ProfitLoss": (1_625_033_000, 217_717_000, 328_572_000, 476_748_000),
    "NetIncomeLossAttributableToNoncontrollingInterest": (
        9_611_000,
        2_000_000,
        2_400_000,
        2_700_000,
    ),
    "WeightedAverageNumberOfSharesOutstandingBasic": (
        2_369_612_000,
        2_348_679_000,
        2_365_196_000,
        2_377_167_000,
    ),
    "WeightedAverageNumberOfDilutedSharesOutstanding": (
        2_565_197_000,
        2_552_818_000,
        2_562_912_000,
        2_571_057_000,
    ),
    "EarningsPerShareBasic": (0.69, 0.09, 0.14, 0.20),
    "EarningsPerShareDiluted": (0.63, 0.08, 0.13, 0.18),
}


def _db(lines=LINES):
    db = {
        name: _FakeColl()
        for name in (
            "normalized_concepts_annual",
            "normalized_concepts_quarterly",
            "concept_values_annual",
            "concept_values_quarterly",
            "stock_splits",
        )
    }
    for local, (annual, *quarters) in lines.items():
        a_id, q_id = ObjectId(), ObjectId()
        base = {
            "cik": CIK,
            "statement_type": "income",
            "concept": f"us-gaap:{local}",
            "line_id": f"ln_{local}",
        }
        db["normalized_concepts_annual"].insert_one({"_id": a_id, **base})
        db["normalized_concepts_quarterly"].insert_one({"_id": q_id, **base})
        db["concept_values_annual"].insert_one(
            {
                "cik": CIK,
                "statement_type": "income",
                "concept_id": a_id,
                "value": float(annual),
                "dimension_value": False,
                "sec_html_sign": {"fact_id": f"a-{local}"},
                "reporting_period": {"fiscal_year": FY, "period_date": "2025-12-31"},
            }
        )
        for n, val in enumerate(quarters, 1):
            db["concept_values_quarterly"].insert_one(
                {
                    "cik": CIK,
                    "statement_type": "income",
                    "concept_id": q_id,
                    "value": float(val),
                    "dimension_value": False,
                    "sec_html_sign": {"fact_id": f"q{n}-{local}"},
                    "reporting_period": {"fiscal_year": FY, "quarter": n},
                }
            )
    return db


def _q4(db, local):
    cid = next(
        c["_id"]
        for c in db["normalized_concepts_quarterly"].docs
        if c["concept"].endswith(local)
    )
    return db["concept_values_quarterly"].find_one(
        {"concept_id": cid, "reporting_period.quarter": 4}
    )


def test_q4_weighted_shares_is_not_the_annual_figure():
    db = _db()
    auto_calculate_q4_for_fiscal_year(db, CIK, FY)
    row = _q4(db, "WeightedAverageNumberOfSharesOutstandingBasic")
    annual = LINES["WeightedAverageNumberOfSharesOutstandingBasic"][0]
    assert row["value"] == 4 * annual - sum(
        LINES["WeightedAverageNumberOfSharesOutstandingBasic"][1:]
    )
    assert row["value"] != annual
    assert row["derived"]["method"] == "q4_weighted_shares"


def test_q4_eps_is_q4_net_income_over_q4_shares():
    db = _db()
    auto_calculate_q4_for_fiscal_year(db, CIK, FY)
    basic = _q4(db, "EarningsPerShareBasic")
    q4_profit = 1_625_033_000 - (217_717_000 + 328_572_000 + 476_748_000)
    q4_nci = 9_611_000 - (2_000_000 + 2_400_000 + 2_700_000)
    q4_shares = 4 * 2_369_612_000 - (2_348_679_000 + 2_365_196_000 + 2_377_167_000)
    assert basic["value"] == round((q4_profit - q4_nci) / q4_shares, 2)
    assert basic["value"] != round(0.69 - (0.09 + 0.14 + 0.20), 2)  # not annual - sum
    rec = basic["derived"]
    assert rec["method"] == "q4_eps"
    assert [i["role"] for i in rec["inputs"]] == ["q4_net_income", "q4_weighted_shares"]
    assert _q4(db, "EarningsPerShareDiluted")["derived"]["method"] == "q4_eps"


def test_q4_eps_is_left_out_when_there_is_no_net_income_to_divide():
    lines = {k: v for k, v in LINES.items() if k not in ("ProfitLoss",)}
    db = _db(lines)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY)
    assert _q4(db, "EarningsPerShareBasic") is None


def test_q4_eps_is_left_out_when_the_share_count_is_missing():
    lines = {k: v for k, v in LINES.items() if "Shares" not in k}
    db = _db(lines)
    auto_calculate_q4_for_fiscal_year(db, CIK, FY)
    assert _q4(db, "EarningsPerShareBasic") is None


def test_the_year_of_a_line_that_replaced_another_has_more_than_its_quarters():
    """D-327: the first quarter of the replaced line is in the year and is not Q4."""
    db = _db({"PaymentsToAcquireInvestments": (100, 0, 30, 20)})
    second = db["concept_values_quarterly"].docs[1]
    second.pop("sec_html_sign")
    second["derived"] = {
        "method": "quarter_from_ytd",
        "inputs": [
            {"role": "q2_ytd", "value": 40, "evidence": {"fact_id": "f"}},
            {
                "role": "earlier quarters of Old",
                "value": 10,
                "evidence": {"line_replaced": True},
            },
        ],
    }
    auto_calculate_q4_for_fiscal_year(db, CIK, FY)
    row = db["normalized_concepts_quarterly"].docs[0]["_id"]
    fourth = db["concept_values_quarterly"].find_one(
        {"concept_id": row, "reporting_period.quarter": 4}
    )
    assert fourth["value"] == 40
