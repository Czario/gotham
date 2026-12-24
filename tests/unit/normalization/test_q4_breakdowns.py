"""A breakdown row gets Q4 by the rules of a line of the statement (D-222)."""

from __future__ import annotations

import mongomock
import pytest
from bson import ObjectId

from gotham.application.xbrl_ingest.q4 import (
    auto_calculate_q4_for_fiscal_year,
    calculate_q4_for_company,
)

CIK = "0000000001"
FY = 2025
LINE = "us-gaap:Revenues"
AXIS = "statementbusinesssegments"


def _row(
    db,
    cadence,
    member="own:AppsMember",
    label="Apps",
    parent=LINE,
    axis=AXIS,
    line_id="ln_apps",
):
    cid = ObjectId()
    db[f"normalized_concepts_{cadence}"].insert_one(
        {
            "_id": cid,
            "cik": CIK,
            "statement_type": "income",
            "concept": member,
            "label": label,
            "concept_name": parent,
            "dimension_concept": True,
            "dimension_signature": f"{axis}={member.lower()}",
            "line_id": line_id,
        }
    )
    return cid


def _value(db, cadence, cid, value, quarter=None, evidence=True, **extra):
    period = {"fiscal_year": FY, "period_date": "2025-12-31"}
    if quarter:
        period["quarter"] = quarter
    db[f"concept_values_{cadence}"].insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept_id": cid,
            "value": float(value),
            "dimension_value": True,
            "reporting_period": period,
            "accession_number": "0000000001-25-000001",
            "form_type": "10-K" if cadence == "annual" else "10-Q",
            **({"sec_html_sign": {"fact_id": f"{cid}-{quarter}"}} if evidence else {}),
            **extra,
        }
    )


def _q4(db):
    return list(
        db["concept_values_quarterly"].find(
            {"reporting_period.quarter": 4, "dimension_value": True}
        )
    )


def _run(db, **kwargs):
    return auto_calculate_q4_for_fiscal_year(
        db, CIK, FY, statement_types=["income"], **kwargs
    )


def _filled(member="own:AppsMember", parent=LINE):
    db = mongomock.MongoClient().db
    a = _row(db, "annual", member, parent=parent)
    q = _row(db, "quarterly", member, parent=parent)
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    return db, q


def test_q4_of_a_breakdown_row_is_the_year_less_three_quarters():
    db, q = _filled()
    assert _run(db) == {"income": 1}
    (row,) = _q4(db)
    assert row["value"] == 25 and row["concept_id"] == q
    assert row["source"] == "auto_q4_from_annual"
    assert row["derived"]["method"] == "q4_from_annual"
    assert [i["role"] for i in row["derived"]["inputs"]] == [
        "annual",
        "q1",
        "q2",
        "q3",
    ]


@pytest.mark.parametrize("missing", [1, 2, 3])
def test_a_missing_quarter_gives_no_q4(missing):
    db, _ = _filled()
    db["concept_values_quarterly"].delete_one({"reporting_period.quarter": missing})
    assert _run(db) == {}
    assert _q4(db) == []


def test_an_input_without_evidence_still_gives_q4():
    db, _ = _filled()
    db["concept_values_quarterly"].update_one(
        {"reporting_period.quarter": 2}, {"$unset": {"sec_html_sign": ""}}
    )
    _run(db)
    assert _q4(db) != []


def test_a_changed_filer_prefix_is_still_the_same_slice():
    db = mongomock.MongoClient().db
    a = _row(db, "annual", "meta:AppsMember")
    q = _row(db, "quarterly", "fb:AppsMember")
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    _run(db)
    assert [r["value"] for r in _q4(db)] == [25]


def test_a_renamed_member_with_the_same_label_and_axis_is_the_same_row():
    db = mongomock.MongoClient().db
    a = _row(db, "annual", "own:NewAppsMember", label="Apps (Note 2)")
    q = _row(db, "quarterly", "own:AppsMember", label="Apps (Note 3)")
    _value(db, "annual", a, 100)
    for n, v in ((1, 20), (2, 25), (3, 30)):
        _value(db, "quarterly", q, v, n)
    _run(db)
    (row,) = _q4(db)
    assert (row["value"], row["concept_id"]) == (25, q)


def test_the_same_member_under_another_line_is_not_the_same_row():
    db, _ = _filled()
    elsewhere = _row(
        db,
        "quarterly",
        parent="us-gaap:OperatingIncomeLoss",
        label="Other",
        line_id="ln_other",
    )
    _value(db, "quarterly", elsewhere, 999, 1)
    _run(db)
    assert [r["value"] for r in _q4(db)] == [25]


def test_a_per_share_breakdown_is_left_to_net_income_and_shares():
    db, _ = _filled(parent="us-gaap:EarningsPerShareBasic")
    assert _run(db) == {}


def test_a_share_count_breakdown_is_averaged_like_its_line():
    db, _ = _filled(parent="us-gaap:WeightedAverageNumberOfSharesOutstandingBasic")
    _run(db)
    (row,) = _q4(db)
    assert row["derived"]["method"] == "q4_weighted_shares"


def test_a_stored_q4_stays_unless_the_run_overwrites():
    db, q = _filled()
    _value(db, "quarterly", q, 7, 4)
    _run(db, on_existing="skip")
    assert [r["value"] for r in _q4(db)] == [7]
    _run(db)
    assert [r["value"] for r in _q4(db)] == [25]
    _run(db)
    assert len(_q4(db)) == 1


def test_a_revised_quarter_makes_a_revised_q4():
    db, _ = _filled()
    db["concept_values_quarterly"].update_one(
        {"reporting_period.quarter": 3},
        {"$set": {"value": 28.0, "is_revised": True, "as_reported": {"value": 30.0}}},
    )
    _run(db)
    (row,) = _q4(db)
    assert row["value"] == 27 and row["is_revised"] is True
    assert row["as_reported"]["value"] == 25
    assert row["revised_info"]["previous_value"] == 25


def test_cal_q4_counts_and_replaces_breakdown_rows_too():
    db, _ = _filled()
    res = calculate_q4_for_company(db, CIK, mode="default", statement_types=["income"])
    assert (res["inserted"], len(_q4(db))) == (1, 1)
    res = calculate_q4_for_company(db, CIK, mode="replace", statement_types=["income"])
    assert (res["deleted"], res["inserted"], len(_q4(db))) == (1, 1, 1)


def _redefined(parent):
    """The year's figure was restated for a region that now covers less (D-257)."""
    db = mongomock.MongoClient().db
    a = _row(db, "annual", "own:RestOfWorldMember", label="Rest", parent=parent)
    q = _row(db, "quarterly", "own:RestOfWorldMember", label="Rest", parent=parent)
    _value(db, "annual", a, 24, as_reported={"value": 150.0}, is_revised=True)
    for n, v in ((1, 28), (2, 33), (3, 37)):
        _value(db, "quarterly", q, v, n)
    _run(db)
    return [r["value"] for r in _q4(db)]


def test_a_restated_region_keeps_the_meaning_its_quarters_have():
    assert _redefined(LINE) == [52]


def test_the_profit_of_a_segment_may_turn_to_a_loss():
    assert _redefined("us-gaap:NetIncomeLoss") == [-74]
