"""check_company: reads stored values and reports; the load summary says so (D-185)."""

from __future__ import annotations

import mongomock
from bson import ObjectId

from gotham.interface.cli.company_quality import (
    check_company_income,
    non_operating_lines,
    quality_lines,
)

CIK = "0001321655"


def _db_with(rows):
    """rows: {(kind, tag, path): {(fy, q): value}}"""
    db = mongomock.MongoClient()["normalize_data"]
    for (kind, tag, path), periods in rows.items():
        cid = ObjectId()
        db[f"normalized_concepts_{kind}"].insert_one(
            {
                "_id": cid,
                "cik": CIK,
                "statement_type": "income",
                "concept": f"us-gaap:{tag}",
                "path": path,
                "dimension_concept": False,
            }
        )
        for (fy, q), val in periods.items():
            rp = {"fiscal_year": fy}
            if q:
                rp["quarter"] = q
            db[f"concept_values_{kind}"].insert_one(
                {
                    "cik": CIK,
                    "statement_type": "income",
                    "concept_id": cid,
                    "value": val,
                    "dimension_value": False,
                    "reporting_period": rp,
                }
            )
    return db


def test_non_operating_lines_come_from_the_tree_between_operating_income_and_pretax():
    db = _db_with(
        {
            ("quarterly", "OperatingIncomeLoss", "005"): {(2024, 1): 1.0},
            ("quarterly", "InvestmentIncomeInterest", "006"): {(2024, 1): 1.0},
            ("quarterly", "OtherNonoperatingIncomeExpense", "007"): {(2024, 1): 1.0},
            (
                "quarterly",
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                "008",
            ): {(2024, 1): 1.0},
            ("quarterly", "IncomeTaxExpenseBenefit", "009"): {(2024, 1): 1.0},
        }
    )
    assert non_operating_lines(db, CIK) == [
        "InvestmentIncomeInterest",
        "OtherNonoperatingIncomeExpense",
    ]


def test_check_company_reads_both_collections_and_finds_a_missing_annual_net_income():
    db = _db_with(
        {
            ("annual", "RevenueFromContractWithCustomerExcludingAssessedTax", "001"): {
                (2024, None): 400.0
            },
            (
                "quarterly",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "001",
            ): {(2024, n): 100.0 for n in (1, 2, 3, 4)},
            ("quarterly", "NetIncomeLoss", "012"): {
                (2024, n): 10.0 for n in (1, 2, 3, 4)
            },
        }
    )
    codes = {f.code for f in check_company_income(db, CIK)}
    assert "net_income_line_not_annual" in codes


def test_quality_lines_levels_and_wording():
    level, lines = quality_lines([])
    assert level == "ok" and "adds up" in lines[0]
    db = _db_with(
        {
            ("annual", "RevenueFromContractWithCustomerExcludingAssessedTax", "001"): {
                (2024, None): 400.0
            },
            (
                "quarterly",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "001",
            ): {(2024, n): 100.0 for n in (1, 2, 3)},
        }
    )
    level, lines = quality_lines(check_company_income(db, CIK))
    assert level == "error" and "blocking" in lines[0]
    assert any("Q4" in ln for ln in lines) and "check_company" in lines[-1]
