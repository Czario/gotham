"""A later filing fills a prior period that holds no value (D-216, D-229)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.revisions.revision_tracker import (
    merge_value_observation,
)
from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.statements.models import Filing, FinancialStatement
from gotham.infrastructure.config.normalization import AppConfig

CIK = "0000000001"
ITEM = {"concept": "x:Sales", "label": "Sales", "period": "2023-01-01 to 2023-12-31"}


def _merge(**flags):
    return merge_value_observation(
        None, value=5.0, form_type="10-K", accession_number="b", **flags
    )


def test_a_filled_gap_is_a_revision_with_no_as_reported_figure():
    got = _merge(is_comparative=True, only_if_revised=True, fill_missing=True)
    assert got["action"] == "insert"
    assert got["is_revised"] is True and got["as_reported"] is None
    assert got["value"] == 5.0 and got["revisions"][0]["accession_number"] == "b"
    info = got["revised_info"]
    assert info["previous_value"] is None and info["revised_by_accession"] == "b"
    assert info["revision_source"] == "reported_later"


def test_revised_only_runs_still_fill_nothing():
    assert _merge(is_comparative=True, only_if_revised=True)["action"] == "skip"


@pytest.fixture
def store(mocker):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    service = FinancialNormalizationService(config)
    db = mongomock.MongoClient()["d"]
    values = SimpleNamespace(
        collection=db.v,
        find_existing_value=lambda *a, **k: None,
        find_dimensional_existing_value=lambda *a, **k: None,
    )
    concepts = SimpleNamespace(
        collection=db.c, find_by_id=lambda i: db.c.find_one({"_id": i})
    )
    service._get_value_repo_by_form_type = Mock(return_value=values)
    service._get_concept_repo_by_form_type = Mock(return_value=concepts)
    return service, db


def _row(db, concept, label="Sales", **more):
    row = {"_id": ObjectId(), "cik": CIK, "concept": concept, "label": label, **more}
    db.c.insert_one({"path": "001", **row})
    return row["_id"]


def _statement():
    return FinancialStatement(
        id=ObjectId(),
        company_cik=CIK,
        filing_id=ObjectId(),
        statement_type="income",
        reporting_period={"fiscal_year": 2023, "period_date": "2023-12-31"},
        created_at=datetime.now(tz=timezone.utc),
        financial_data=[],
    )


def _fill(service, cid, *, dimensional=False, fill=True):
    flags = {"is_comparative": True, "only_if_revised": True, "fill_missing": fill}
    filing = Filing(id=ObjectId(), form_type="10-K", accession_number="b")
    if dimensional:
        service._create_dimensional_value_record(
            cid, _statement(), filing, {**ITEM, "value": 7.0}, **flags
        )
    else:
        service._create_value_record(
            cid, _statement(), filing, {**ITEM, "value": 7.0}, 7.0, **flags
        )


@pytest.mark.parametrize("dimensional", [False, True])
def test_the_empty_cell_is_filled(store, dimensional):
    service, db = store
    cid = _row(db, "x:Sales", dimension_concept=dimensional)
    _fill(service, cid, dimensional=dimensional, fill=False)
    assert db.v.count_documents({}) == 0
    _fill(service, cid, dimensional=dimensional)
    (doc,) = db.v.find({})
    assert (doc["concept_id"], doc["value"], doc["is_revised"]) == (cid, 7.0, True)
    assert "as_reported" not in doc


@pytest.mark.parametrize("dimensional", [False, True])
def test_a_figure_already_shown_under_the_same_line_is_not_added_twice(
    store, dimensional
):
    service, db = store
    old = _row(db, "x:SalesOld", dimension_concept=dimensional)
    new = _row(db, "x:Sales", dimension_concept=dimensional)
    db.v.insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept_id": old,
            "value": 7.0,
            "reporting_period": {"fiscal_year": 2023},
        }
    )
    _fill(service, new, dimensional=dimensional)
    assert db.v.count_documents({}) == 1


def _tax(service, value, accession, *, comparative=False, reversed_=False):
    item = {**ITEM, "sec_html_sign": {"fact_id": accession, "reversed": reversed_}}
    service._create_value_record(
        ObjectId(),
        _statement(),
        Filing(
            id=ObjectId(),
            form_type="10-K",
            accession_number=accession,
            filing_date="2024-02-01",
        ),
        item,
        value,
        is_comparative=comparative,
    )


def test_reloading_a_filing_starts_again_from_the_printed_sign(store):
    service, db = store
    _row(db, "x:Sales")
    stored = {
        "_id": ObjectId(),
        "value": 50.0,  # printed as (50)
        "accession_number": "a",
        "form_type": "10-K",
        "sec_html_sign": {"fact_id": "a", "reversed": True, "aligned": True},
        "as_reported": {"value": 50.0, "accession_number": "a"},
        "revisions": [
            {"value": 50.0, "accession_number": "a", "role": "original_primary"}
        ],
    }
    db.v.insert_one(dict(stored))
    service._get_value_repo_by_form_type().find_existing_value = lambda *a, **k: (
        db.v.find_one({})
    )
    _tax(service, -50.0, "a", reversed_=True)
    doc = db.v.find_one({})
    assert doc["value"] == -50.0 and doc["as_reported"]["value"] == -50.0
    assert not doc["sec_html_sign"].get("aligned")
    assert doc["is_revised"] is False


@pytest.mark.parametrize("dimensional", [False, True])
@pytest.mark.parametrize(
    ("reversed_now", "printed", "stored", "aligned"),
    [
        (False, 60.0, -60.0, True),  # the other convention: turned, and marked
        (True, 60.0, 60.0, False),  # the same convention: a charge became a gain
        (None, 60.0, 60.0, False),  # not said: kept as filed
    ],
)
def test_a_comparative_is_turned_only_when_it_is_printed_the_other_way(
    store, dimensional, reversed_now, printed, stored, aligned
):
    service, db = store
    cid = _row(db, "x:Sales", dimension_concept=dimensional)
    db.v.insert_one(
        {
            "value": -50.0,
            "accession_number": "a",
            "form_type": "10-K",
            "filing_date": "2023-02-01",
            "sec_html_sign": {"fact_id": "a", "reversed": True},
        }
    )
    repo = service._get_value_repo_by_form_type()
    repo.find_existing_value = lambda *a, **k: db.v.find_one({})
    repo.find_dimensional_existing_value = lambda *a, **k: db.v.find_one({})
    service._enrich_revised_info_with_evidence = lambda cik, merged, *a, **k: merged[
        "revised_info"
    ]
    mark = {"fact_id": "b"}
    if reversed_now is not None:
        mark["reversed"] = reversed_now
    item = {**ITEM, "value": printed, "sec_html_sign": mark}
    filing = Filing(
        id=ObjectId(), form_type="10-K", accession_number="b", filing_date="2024-02-01"
    )
    if dimensional:
        service._create_dimensional_value_record(
            cid, _statement(), filing, item, is_comparative=True
        )
    else:
        service._create_value_record(
            cid, _statement(), filing, item, printed, is_comparative=True
        )
    doc = db.v.find_one({})
    assert doc["value"] == stored
    assert bool(doc["sec_html_sign"].get("aligned")) is aligned
