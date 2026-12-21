"""The concept name of the latest filing period names the row, however it was matched (D-213)."""

from datetime import datetime, timezone
from unittest.mock import Mock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.statements.models import StatementBundle
from gotham.infrastructure.config.normalization import AppConfig
from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

CIK = "0001652044"
STORED = "us-gaap:OperatingExpenses"
STORED_END = "2023-12-31"
NEWER_END = "2024-12-31"
OLDER_END = "2021-12-31"


def _service(mocker, stored_row):
    db = mongomock.MongoClient()["t"]
    row_id = ObjectId()
    db.concepts.insert_one(
        {
            "_id": row_id,
            "cik": CIK,
            "statement_type": "income",
            "dimension_concept": False,
            "label": "Total operating expenses",
            "path": "004",
            "order_key": "d",
            **stored_row,
        }
    )
    db.values.insert_one(
        {"concept_id": row_id, "reporting_period": {"period_date": STORED_END}}
    )
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    service = FinancialNormalizationService(config)
    service.concept_cache = {}
    repo = ConceptRepository(Mock(target_db=db), "concepts")
    mocker.patch.object(service, "_get_concept_repo_by_form_type", return_value=repo)
    mocker.patch.object(
        service, "_get_value_repo_by_form_type", return_value=Mock(collection=db.values)
    )
    return service, db, row_id


def _load(service, incoming, end, **extra):
    item = {"label": "Total operating expenses", "end_date": end, **incoming, **extra}
    return service._get_or_create_concept(
        cik=CIK, statement_type="income", item=item, form_type="10-K"
    )


# (how the stored row is matched, the stored row, the incoming concept, extra item fields)
MATCHES = {
    "alias": (
        {"aliases": ["custom:Earlier", "system:OperatingExpenses"]},
        {"concept": "system:OperatingExpenses"},
        {},
    ),
    "cross-prefix": ({}, {"concept": "ifrs-full:OperatingExpenses"}, {}),
    "label": ({}, {"concept": "us-gaap:CostsAndExpenses"}, {}),
    "agent-decided": (
        {},
        {"concept": "us-gaap:CostsAndExpenses"},
        {"_concept_target": STORED},
    ),
}


@pytest.mark.parametrize("how", MATCHES)
def test_newer_filing_names_the_row_and_the_old_name_becomes_an_alias(mocker, how):
    stored_extra, incoming, extra = MATCHES[how]
    service, db, row_id = _service(
        mocker, {"concept": STORED, "aliases": ["custom:Earlier"], **stored_extra}
    )

    assert _load(service, incoming, NEWER_END, **extra) == row_id

    row = db.concepts.find_one({"_id": row_id})
    assert db.concepts.count_documents({}) == 1
    assert row["concept"] == incoming["concept"]
    assert STORED in row["aliases"]
    assert "custom:Earlier" in row["aliases"]
    assert incoming["concept"] not in row["aliases"]
    assert len(row["aliases"]) == len(set(row["aliases"]))


@pytest.mark.parametrize("how", MATCHES)
def test_older_filing_never_takes_the_name_but_is_remembered(mocker, how):
    stored_extra, incoming, extra = MATCHES[how]
    service, db, row_id = _service(
        mocker, {"concept": STORED, "aliases": ["custom:Earlier"], **stored_extra}
    )

    _load(service, incoming, OLDER_END, **extra)

    row = db.concepts.find_one({"_id": row_id})
    assert row["concept"] == STORED
    assert incoming["concept"] in row["aliases"]
    assert "custom:Earlier" in row["aliases"]
    assert STORED not in row["aliases"]


@pytest.mark.parametrize("how", MATCHES)
def test_same_period_keeps_the_stored_name(mocker, how):
    stored_extra, incoming, extra = MATCHES[how]
    service, db, row_id = _service(mocker, {"concept": STORED, **stored_extra})

    _load(service, incoming, STORED_END, **extra)

    assert db.concepts.find_one({"_id": row_id})["concept"] == STORED


def test_a_second_newer_filing_keeps_every_earlier_name(mocker):
    service, db, row_id = _service(mocker, {"concept": STORED})

    _load(
        service,
        {"concept": "us-gaap:CostsAndExpenses"},
        NEWER_END,
        _concept_target=STORED,
    )
    service.concept_cache = {}
    _load(
        service,
        {"concept": "us-gaap:OperatingCostsAndExpenses"},
        "2025-12-31",
        _concept_target="us-gaap:CostsAndExpenses",
    )

    row = db.concepts.find_one({"_id": row_id})
    assert row["concept"] == "us-gaap:OperatingCostsAndExpenses"
    assert sorted(row["aliases"]) == sorted([STORED, "us-gaap:CostsAndExpenses"])


def test_the_name_already_in_use_changes_nothing(mocker):
    service, db, row_id = _service(mocker, {"concept": STORED, "aliases": [STORED]})

    _load(service, {"concept": STORED}, NEWER_END)

    row = db.concepts.find_one({"_id": row_id})
    assert row["concept"] == STORED
    assert STORED not in row.get("aliases", [])


def test_a_load_records_which_filing_reported_the_new_name(mocker):
    service, db, row_id = _service(mocker, {"concept": STORED})
    item = {
        "concept": "system:OperatingExpenses",
        "label": "Total operating expenses",
        "end_date": NEWER_END,
    }
    service._get_or_create_concept(
        cik=CIK,
        statement_type="income",
        item=item,
        form_type="10-K",
        accession="0001-25-000009",
    )
    history = {
        h["concept"]: h for h in db.concepts.find_one({"_id": row_id})["name_history"]
    }
    assert history["system:OperatingExpenses"]["first_accession"] == "0001-25-000009"
    assert history["system:OperatingExpenses"]["last_period"] == NEWER_END
    assert history[STORED]["source"] == "seed"


def test_a_later_filing_of_the_same_load_still_names_the_row(mocker):
    """Row ids are kept for one filing, so the second one updates the label too."""
    service, db, row_id = _service(mocker, {"concept": STORED})
    mocker.patch.object(service, "_ensure_company_in_target_from_dict")
    mocker.patch.object(service, "_persist_comparative_period_slices")
    mocker.patch.object(service, "_create_value_record")
    for year, label in ((2024, "Operating costs"), (2025, "Costs and expenses")):
        end = f"{year}-12-31"
        service.persist_statement_bundle(
            StatementBundle(
                company_cik=CIK,
                statement_type="income",
                form_type="10-K",
                reporting_period={"fiscal_year": year, "period_date": end},
                created_at=datetime.now(tz=timezone.utc),
                statement_id=ObjectId(),
                filing_id=ObjectId(),
                concepts=[
                    {"concept": STORED, "label": label, "value": 1.0, "end_date": end}
                ],
                company_doc={"cik": CIK},
            )
        )
        db.values.insert_one(
            {"concept_id": row_id, "reporting_period": {"period_date": end}}
        )
        assert db.concepts.find_one({"_id": row_id})["label"] == label
    assert db.concepts.count_documents({}) == 1
