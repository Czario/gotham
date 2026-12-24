"""Q4 of a balance in the cash flow statement, and of the opening cash (D-282)."""

import mongomock

from gotham.application.xbrl_ingest.cash_flow_lines import BEGINNING_BALANCE
from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

BASE = {"cik": "1", "statement_type": "cashflow"}
RESTRICTED = "us-gaap:RestrictedCashAndCashEquivalents"
CASH = "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
CHANGE = CASH + "PeriodIncreaseDecreaseIncludingExchangeRateEffect"
ON_DATE = {"sign_info": {"sign_from": "xbrl", "instant": True}}


def _restated(first, now):
    return {
        "value": now,
        "is_revised": True,
        "accession_number": "a-later",
        "as_reported": {"value": first, "accession_number": "a-own"},
        "revised_info": {"revised_by_accession": "a-later"},
    }


def _q4(lines, paths=()):
    """``lines``: tag -> (annual value fields, Q1-Q3 values, shared fields)."""
    db = mongomock.MongoClient().db
    for n, (tag, (year, quarters, shared)) in enumerate(lines.items()):
        row = {**BASE, "concept": tag, "line_id": f"ln_{n}", "dimension_concept": False}
        for cadence in ("annual", "quarterly"):
            place = {"path": dict(paths).get(tag, f"{n + 1:03d}"), "order_key": "a"}
            db[f"normalized_concepts_{cadence}"].insert_one(
                {**row, **place, "_id": f"{cadence} {n}"}
            )
        value = {**BASE, "dimension_value": False, "reported_concept": tag, **shared}
        db.concept_values_annual.insert_one(
            {
                **value,
                "concept_id": f"annual {n}",
                "accession_number": "a-own",
                "reporting_period": {"fiscal_year": 2020},
                **year,
            }
        )
        for q, figure in enumerate(quarters, 1):
            db.concept_values_quarterly.insert_one(
                {
                    **value,
                    "concept_id": f"quarterly {n}",
                    "accession_number": f"q{q}",
                    "value": figure,
                    "reporting_period": {"fiscal_year": 2020, "quarter": q},
                }
            )
    auto_calculate_q4_for_fiscal_year(db, "1", 2020, statement_types=["cashflow"])
    names = {r["_id"]: r["concept"] for r in db.normalized_concepts_quarterly.find({})}
    return {
        names[v["concept_id"]]: v
        for v in db.concept_values_quarterly.find({"reporting_period.quarter": 4})
    }


def test_a_restated_balance_is_its_q4_also_when_the_filing_merged_other_lines():
    merged = {
        "value": None,
        "merged_away": {"accession_number": "a-later"},
        "as_reported": {"value": 24.0, "accession_number": "a-own"},
    }
    found = _q4(
        {
            RESTRICTED: (_restated(241.0, 378.0), (137.0, 308.0, 222.0), ON_DATE),
            "x:Merged": (merged, (6.0, 6.0, 6.0), {}),
            "x:Flow": (_restated(100.0, 124.0), (20.0, 20.0, 20.0), {}),
        }
    )
    assert found[RESTRICTED]["value"] == 378.0
    assert [r["value"] for r in found[RESTRICTED]["revisions"]] == [241.0, 378.0]
    assert found["x:Flow"]["value"] == 40.0  # an amount stays on its quarters' lines


def test_the_opening_balance_of_q4_has_no_figure_of_its_own_filing():
    found = _q4(
        {
            CASH: ({"value": 90.0}, (60.0, 70.0, 80.0), ON_DATE),
            CHANGE: ({"value": 40.0}, (10.0, 10.0, 10.0), {}),
            BEGINNING_BALANCE: ({"value": 50.0}, (50.0, 60.0, 70.0), {}),
        }
    )
    opening = found[BEGINNING_BALANCE]
    assert opening["value"] == 80.0
    assert "revisions" not in opening and "as_reported" not in opening


def test_a_line_first_given_by_the_merging_filing_gets_no_q4_of_its_own():
    """D-299: its amount is in the quarters, and so in the Q4, of the old lines."""
    merged = {
        "value": None,
        "merged_away": {"accession_number": "a-later"},
        "as_reported": {"value": 100.0, "accession_number": "a-own"},
    }
    joined = {"value": 140.0, "accession_number": "a-later"}
    found = _q4(
        {
            "x:Sales": (merged, (20.0, 20.0, 20.0), {}),
            "x:SalesAndMaturities": (joined, (), {}),
        }
    )
    assert {tag: v["value"] for tag, v in found.items()} == {"x:Sales": 40.0}


def test_a_balance_split_into_two_later_leaves_the_fourth_quarter_too():
    """D-303: restricted cash of 915 became 294 and 621; Q4 kept all three."""
    split = {
        "value": None,
        "merged_away": {"accession_number": "a-later"},
        "as_reported": {"value": 915.0, "accession_number": "a-own"},
    }
    found = _q4(
        {
            RESTRICTED: (split, (467.0, 797.0, 943.0), ON_DATE),
            "x:Current": ({"value": 294.0, "accession_number": "a-later"}, (), ON_DATE),
            "x:Rest": ({"value": 621.0, "accession_number": "a-later"}, (), ON_DATE),
        }
    )
    assert {tag: v["value"] for tag, v in found.items()} == {
        "x:Current": 294.0,
        "x:Rest": 621.0,
    }


def test_quarters_merged_in_one_section_say_nothing_about_another():
    """D-305: a merged operating line let the new financing line keep a second Q4."""
    merged = {
        "value": None,
        "merged_away": {"accession_number": "a-later"},
        "as_reported": {"value": 100.0, "accession_number": "a-own"},
    }
    joined = {"value": -55.0, "accession_number": "a-later"}
    found = _q4(
        {
            "x:LeaseExit": (merged, (None, 5.0, 5.0), {"merged_away": {"by": "q"}}),
            "x:Withheld": (merged, (20.0, 20.0, 20.0), {}),
            "x:OtherFinancing": (joined, (), {}),
        },
        {"x:LeaseExit": "001.001", "x:Withheld": "003.001"}
        | {"x:OtherFinancing": "003.002"},
    )
    assert {tag: v["value"] for tag, v in found.items()} == {"x:Withheld": 40.0}


def test_a_small_line_merged_in_the_quarters_does_not_give_a_second_q4():
    """D-305, in one section: 42,586 was in Q4 twice since another line of 47 moved."""

    def merged(first):
        return {
            "value": None,
            "merged_away": {"accession_number": "a-later"},
            "as_reported": {"value": first, "accession_number": "a-own"},
        }

    joined = {"value": 140.0, "accession_number": "a-later"}
    found = _q4(
        {
            "x:Stakes": (merged(9.0), (None, 4.0, 4.0), {"merged_away": {"by": "q"}}),
            "x:Sales": (merged(100.0), (20.0, 20.0, 20.0), {}),
            "x:SalesAndMaturities": (joined, (), {}),
        },
        {"x:Stakes": "002.001", "x:Sales": "002.002"}
        | {"x:SalesAndMaturities": "002.003"},
    )
    assert "x:SalesAndMaturities" not in found and found["x:Sales"]["value"] == 40.0
