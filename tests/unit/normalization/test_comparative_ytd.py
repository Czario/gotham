"""Comparative year-to-date cash flows become quarters in the stored sign (D-219)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.comparative import (
    extract_comparative_period_slices,
)
from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.earnings.deaccumulate import ytd_in_stored_sign
from gotham.domain.statements.models import Filing
from gotham.infrastructure.config.normalization import AppConfig
from gotham.infrastructure.verification.sec_html_gate import _is_balance_item

CIK = "0000000001"
PAY = "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"


def test_the_stored_quarters_decide_the_sign():
    assert ytd_in_stored_sign(30.0, [-13.0], -17.0) == -30.0
    assert ytd_in_stored_sign(-30.0, [-13.0], -17.0) == -30.0
    assert ytd_in_stored_sign(30.0, [13.0], 17.0) == 30.0
    # a restated size keeps the stored sign too
    assert ytd_in_stored_sign(34.0, [-13.0], -17.0) == -34.0


@pytest.mark.parametrize(
    ("item", "balance"),
    [
        ({"period_type": "instant"}, True),
        ({"period_type": "duration", "period": "2025-09-30"}, False),
        ({"period": "2025-09-30 00:00:00"}, True),
        ({"period": "2025-01-01 to 2025-09-30"}, False),
        ({}, False),
    ],
)
def test_a_balance_is_told_by_its_xbrl_period(item, balance):
    assert _is_balance_item(item) is balance


@pytest.fixture
def store(mocker):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    service = FinancialNormalizationService(config)
    db = mongomock.MongoClient()["d"]
    row = ObjectId()
    db.c.insert_one({"_id": row, "cik": CIK, "concept": PAY, "path": "001"})

    def find_value(cid, rp, **_):
        return db.v.find_one(
            {
                "concept_id": cid,
                "reporting_period.fiscal_year": rp["fiscal_year"],
                "reporting_period.quarter": rp.get("quarter"),
            }
        )

    values = SimpleNamespace(collection=db.v, find_existing_value=find_value)
    concepts = SimpleNamespace(
        collection=db.c,
        find_by_id=lambda i: db.c.find_one({"_id": i}),
        find_existing=lambda *a, **k: db.c.find_one({"_id": row}),
    )
    service._get_value_repo_by_form_type = Mock(return_value=values)
    service._get_concept_repo_by_form_type = Mock(return_value=concepts)
    service._enrich_revised_info_with_evidence = lambda cik, merged, *a, **k: merged[
        "revised_info"
    ]
    for quarter, value in ((1, -13e9), (2, -17e9)):
        db.v.insert_one(
            {
                "cik": CIK,
                "statement_type": "cashflow",
                "concept_id": row,
                "value": value,
                "calculated": True,
                "accession_number": f"a{quarter}",
                "form_type": "10-Q",
                "filing_date": f"2025-0{quarter * 3 + 1}-30",
                "reporting_period": {"fiscal_year": 2025, "quarter": quarter},
            }
        )
    return service, db, row


def _later(service, value, kind="ytd_6m", quarter=2, **item):
    _later_filing(service, [{"concept": PAY, "value": value, **item}], kind, quarter)


def _later_filing(service, given, kind, quarter, statement_type="cashflow"):
    service.last_changed_years = set()
    service._persist_comparative_period_slices(
        bundle=SimpleNamespace(
            comparative_periods=[
                {
                    "target_form_type": "10-Q",
                    "period_kind": kind,
                    "reporting_period": {"fiscal_year": 2025, "quarter": quarter},
                    "concepts": given,
                }
            ]
        ),
        filing=Filing(
            id=ObjectId(),
            form_type="10-Q",
            accession_number="b",
            filing_date="2026-07-30",
        ),
        statement=SimpleNamespace(
            id=ObjectId(),
            company_cik=CIK,
            statement_type=statement_type,
            created_at=datetime.now(tz=timezone.utc),
        ),
        concept_mapping={},
        dimensional_concept_mapping={},
    )


def _quarter(db, quarter):
    return db.v.find_one({"reporting_period.quarter": quarter})


def test_a_plain_year_to_date_payment_is_not_added_to_bracketed_quarters(store):
    service, db, _ = store
    _later(service, 30e9)
    assert _quarter(db, 2)["value"] == -17e9
    assert service.last_changed_years == set()


def test_a_restated_year_to_date_changes_the_quarter_and_names_the_year(store):
    service, db, _ = store
    _later(service, 34e9)
    assert _quarter(db, 2)["value"] == -21e9
    assert service.last_changed_years == {2025}


def test_a_value_an_earlier_load_got_wrong_is_put_right(store):
    service, db, _ = store
    good = {"value": -17e9, "accession_number": "a2", "form_type": "10-Q"}
    db.v.update_one(
        {"reporting_period.quarter": 2},
        {
            "$set": {
                "value": -43e9,
                "is_revised": True,
                "as_reported": good,
                "revisions": [
                    {**good, "role": "original_primary", "filing_date": "2025-07-30"},
                    {
                        "value": -43e9,
                        "accession_number": "b",
                        "role": "comparative_revision",
                        "filing_date": "2026-07-30",
                    },
                ],
            }
        },
    )
    _later(service, 30e9)
    doc = _quarter(db, 2)
    assert doc["value"] == -17e9 and doc["is_revised"] is False
    assert service.last_changed_years == {2025}


def test_a_balance_is_never_made_into_a_quarter(store):
    service, db, _ = store
    _later(service, 99e9, sign_info={"status": "unverified", "instant": True})
    assert _quarter(db, 2)["value"] == -17e9


def test_a_three_month_column_that_fills_a_gap_counts_as_a_quarter(store):
    service, db, row = store
    db.v.insert_one(
        {
            "cik": CIK,
            "statement_type": "cashflow",
            "concept_id": ObjectId(),
            "value": 1.0,
            "reporting_period": {"fiscal_year": 2025, "quarter": 3},
        }
    )
    _later(service, -5e9, kind="quarterly", quarter=3, label="Purchases")
    filled = db.v.find_one({"concept_id": row, "reporting_period.quarter": 3})
    assert filled["value"] == -5e9 and filled["calculated"] is True


def test_a_comparative_carries_its_label_role_and_period_type():
    role = "http://www.xbrl.org/2009/role/negatedLabel"
    (part,) = extract_comparative_period_slices(
        [
            {
                "concept": PAY,
                "preferred_label_role": role,
                "comparative_facts": [
                    {
                        "concept": PAY,
                        "value": 30.0,
                        "period_type": "duration",
                        "start_date": "2025-01-01",
                        "end_date": "2025-06-30",
                    }
                ],
            }
        ],
        statement_type="cashflow",
        form_type="10-Q",
        primary_reporting_period={
            "fiscal_year": 2026,
            "quarter": 2,
            "period_date": "2026-06-30",
        },
        company_doc={"corporate_info": {"fiscal_year_end": "1231"}},
    )
    assert part["period_kind"] == "ytd_6m"
    assert part["concepts"][0]["preferred_label_role"] == role
    assert part["concepts"][0]["period_type"] == "duration"


@pytest.mark.parametrize("instant", [True, False])
def test_a_stored_balance_without_its_mark_gets_it_though_the_figure_is_equal(
    store, instant
):
    service, db, _ = store
    db.v.update_one(
        {"reporting_period.quarter": 2},
        {
            "$set": {
                "sign_info": {"status": "unverified"},
                "derived": {"method": "quarter_from_ytd", "inputs": []},
            }
        },
    )
    mark = {"status": "unverified", **({"instant": True} if instant else {})}
    _later(service, -17e9, kind="quarterly", sign_info=mark)
    doc = _quarter(db, 2)
    assert doc["value"] == -17e9
    assert bool(doc["sign_info"].get("instant")) is instant
    assert ("derived" in doc) is not instant


NEGATED = {"sign_from": "xbrl_negated_label"}


def _filed_as(db, mark):
    db.v.update_one({"reporting_period.quarter": 1}, {"$set": {"sign_info": mark}})


def test_a_restated_figure_can_change_direction(store):
    """D-265: 16 of prepaid expenses became -428; both filings print the line negated."""
    service, db, _ = store
    _filed_as(db, NEGATED)
    _later(service, 428e9, sign_info=NEGATED)
    assert _quarter(db, 2)["value"] == 441e9


def test_a_figure_printed_the_other_way_is_turned_before_it_is_subtracted(store):
    service, db, _ = store
    _filed_as(db, NEGATED)
    _later(service, 34e9, sign_info={"sign_from": "xbrl"})
    assert _quarter(db, 2)["value"] == -21e9


def test_the_stored_total_with_the_other_sign_is_not_a_change(store):
    service, db, _ = store
    _filed_as(db, NEGATED)
    _later(service, 30e9, sign_info=NEGATED)
    assert _quarter(db, 2)["value"] == -17e9
    assert service.last_changed_years == set()


def test_a_year_to_date_figure_has_the_quarters_of_a_replaced_line_too(store):
    """D-327: 4 of the 34 were on the line this one replaced, and are no part of Q2."""
    service, db, _ = store
    derived = {
        "method": "quarter_from_ytd",
        "inputs": [
            {"role": "q2_ytd", "value": -34e9, "evidence": {"fact_id": "f"}},
            {
                "role": "earlier quarters of Old",
                "value": -4e9,
                "evidence": {"line_replaced": True},
            },
        ],
    }
    db.v.update_one({"reporting_period.quarter": 2}, {"$set": {"derived": derived}})
    third = {**_quarter(db, 2), "value": -9e9}
    third.pop("_id")
    third.pop("derived")
    third["reporting_period"] = {"fiscal_year": 2025, "quarter": 3}
    db.v.insert_one(third)
    _later(service, -43e9, kind="ytd_9m", quarter=3)
    assert _quarter(db, 3)["value"] == -9e9
    assert service.last_changed_years == set()


def test_a_restated_sign_and_a_dropped_line_are_proven_by_the_later_filing(store):
    """D-331: the lines the later 10-Q gives are its total only that way"""
    service, db, _ = store
    db.c.delete_many({})
    db.v.delete_many({})
    before = {
        "us-gaap:NetCash": ("001", 309e6),
        "us-gaap:NetIncomeLoss": ("001.001", 196e6),
        "us-gaap:Depreciation": ("001.002", 118e6),
        "us-gaap:OtherNoncash": ("001.003", 4e6),
        "us-gaap:ExcessTaxBenefit": ("001.004", -9e6),
    }
    for tag, (path, value) in before.items():
        db.c.insert_one(
            {
                "_id": tag,
                "cik": CIK,
                "statement_type": "cashflow",
                "concept": tag,
                "path": path,
                "dimension_concept": False,
            }
        )
        db.v.insert_one(
            {
                "cik": CIK,
                "statement_type": "cashflow",
                "concept_id": tag,
                "value": value,
                "accession_number": "a1",
                "form_type": "10-Q",
                "filing_date": "2025-04-30",
                "reporting_period": {"fiscal_year": 2025, "quarter": 1},
            }
        )
    repo = service._get_concept_repo_by_form_type("10-Q")
    repo.find_existing = lambda cik, st, name, **k: db.c.find_one({"_id": name})
    given = [
        {"concept": "us-gaap:NetCash", "value": 322e6},
        {"concept": "us-gaap:NetIncomeLoss", "value": 208e6},
        {"concept": "us-gaap:Depreciation", "value": 118e6},
        {"concept": "us-gaap:OtherNoncash", "value": -4e6},
    ]
    _later_filing(service, given, "quarterly", 1)
    now = {v["concept_id"]: v for v in db.v.find({})}
    assert now["us-gaap:OtherNoncash"]["value"] == -4e6
    assert now["us-gaap:OtherNoncash"]["as_reported"]["value"] == 4e6
    assert now["us-gaap:ExcessTaxBenefit"]["value"] is None
    assert service.last_changed_years == {2025}


def test_a_later_filing_leaves_a_note_on_each_balance_and_finds_its_second_row(store):
    """D-337: unchanged figures say who gave them again; a line that stands in another
    section in this period gets no second figure in the first one."""
    service, db, _ = store
    db.c.delete_many({})
    db.v.delete_many({})
    rows = {
        "x:Accrued": ("001", 900e6, {}),
        "x:Wages": ("001.001", 900e6, {}),
        "x:Rent": ("001.002", None, {}),
        "second": ("002.001", 8e6, {"concept": "x:Rent", "other_place_of": "x:Rent"}),
    }
    base = {"cik": CIK, "statement_type": "balancesheet"}
    for row, (path, value, more) in rows.items():
        db.c.insert_one(
            {
                **base,
                "_id": row,
                "concept": row,
                "path": path,
                "dimension_concept": False,
                **more,
            }
        )
        if value is not None:
            db.v.insert_one(
                {
                    **base,
                    "concept_id": row,
                    "value": value,
                    "accession_number": "a1",
                    "form_type": "10-Q",
                    "filing_date": "2025-04-30",
                    "reporting_period": {"fiscal_year": 2025, "quarter": 1},
                }
            )
    # the section the second row stands in has a total of its own
    db.c.insert_one({**base, "_id": "top", "concept": "x:Later", "path": "002"})
    db.v.insert_one(
        {**db.v.find_one({"concept_id": "second"}, {"_id": 0}), "concept_id": "top"}
    )
    repo = service._get_concept_repo_by_form_type("10-Q")
    repo.find_existing = lambda cik, st, name, **k: db.c.find_one({"_id": name})
    given = [
        {"concept": "x:Wages", "value": 900e6},
        {"concept": "x:Rent", "value": 8e6},
    ]
    for _ in range(2):
        _later_filing(service, given, "quarterly", 1, "balancesheet")
    by = {"accession_number": "b", "form_type": "10-Q", "filing_date": "2026-07-30"}
    now = {v["concept_id"]: v for v in db.v.find({})}
    assert now["x:Wages"]["given_by"] == now["second"]["given_by"] == [by]
    assert "given_by" not in now["x:Accrued"]
    assert "x:Rent" not in now
