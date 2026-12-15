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
    for name in (
        "normalization_repos.DatabaseConnection",
        "processing_tracker.DatabaseTracker",
    ):
        mocker.patch(f"gotham.infrastructure.storage.mongo.{name}")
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
    service.last_changed_years = set()
    service._persist_comparative_period_slices(
        bundle=SimpleNamespace(
            comparative_periods=[
                {
                    "target_form_type": "10-Q",
                    "period_kind": kind,
                    "reporting_period": {"fiscal_year": 2025, "quarter": quarter},
                    "concepts": [{"concept": PAY, "value": value, **item}],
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
            statement_type="cashflow",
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
    _later(service, 99e9, sec_verification={"status": "unverified", "instant": True})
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
                "sec_verification": {"status": "unverified"},
                "derived": {"method": "quarter_from_ytd", "inputs": []},
            }
        },
    )
    mark = {"status": "unverified", **({"instant": True} if instant else {})}
    _later(service, -17e9, kind="quarterly", sec_verification=mark)
    doc = _quarter(db, 2)
    assert doc["value"] == -17e9
    assert bool(doc["sec_verification"].get("instant")) is instant
    assert ("derived" in doc) is not instant
