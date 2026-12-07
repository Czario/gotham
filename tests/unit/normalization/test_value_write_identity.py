"""Regression tests for the value-write identity bugs.

Two coupled bugs caused a production ``DuplicateKeyError`` when reloading
AAPL's FY2026 Q3 10-Q:

1. ``_create_value_record`` built its own dedup query containing
   ``statement_type``, ``form_type``, ``calculated`` and
   ``reporting_period.period_date`` — all NARROWER than the DB unique index
   ``(cik, concept_id, reporting_period.fiscal_year, .quarter)``.  When any of
   those extra fields drifted (e.g. a different ``period_date`` on a row written
   by an earlier run), the lookup missed a row the index considered identical
   and the subsequent ``insert_one`` raised E11000.

2. ``--reload`` deleted by *accession number* while writes are unique by
   *period*, so a same-period row written under another accession survived — and
   the replacement write either skipped it (stale data) or collided with it.

These tests pin the fixes: the dedup must use the index-aligned repository
finder, and a reload must replace in place.
"""

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from bson import ObjectId

from gotham.infrastructure.config.normalization import AppConfig
from gotham.domain.statements.models import Filing, FinancialStatement
from gotham.application.normalization.service import (
    FinancialNormalizationService,
)
from tests.support.fake_verifier import VerifyEverything


@pytest.fixture
def service(mocker):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    mocker.patch(
        "gotham.infrastructure.storage.mongo.processing_tracker.DatabaseTracker"
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    return FinancialNormalizationService(config)


def _statement(reporting_period=None):
    return FinancialStatement(
        id=ObjectId(),
        company_cik="0000320193",
        filing_id=ObjectId(),
        statement_type="income",
        reporting_period=reporting_period
        or {"fiscal_year": 2026, "quarter": 3, "period_date": "2026-06-30"},
        created_at=datetime.now(tz=timezone.utc),
        financial_data=[],
    )


def _filing(form_type="10-Q"):
    return Filing(id=ObjectId(), form_type=form_type, accession_number="acc-1")


ITEM = {
    "concept": "us-gaap:Revenues",
    "label": "Revenue",
    "value": 999.0,
    "period": "2026-03-29 00:00:00 to 2026-06-27 00:00:00",
}


def test_dedup_uses_the_unique_index_aligned_finder(service):
    """The old hand-built query (statement_type/form_type/calculated/period_date)
    must no longer be used — it was narrower than the unique index."""
    repo = Mock()
    existing_id = ObjectId()
    repo.find_existing_value.return_value = {
        "_id": existing_id,
        "value": 111111.0,
        "accession_number": "acc-0",
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    result = service._create_value_record(
        ObjectId(), _statement(), _filing(), dict(ITEM), 999.0
    )

    assert result == existing_id
    repo.find_existing_value.assert_called_once()
    args, kwargs = repo.find_existing_value.call_args
    assert kwargs["company_cik"] == "0000320193"
    assert kwargs["dimension_value"] is False
    assert args[1].get("fiscal_year") == 2026 and args[1].get("quarter") == 3
    # The narrow, crash-prone path is gone.
    repo.collection.find_one.assert_not_called()
    repo.collection.insert_one.assert_not_called()


def test_dedup_finder_ignores_drifting_metadata(service):
    """A row found for the period is reused regardless of the incoming
    period_date/statement_type — mirroring the unique index, which ignores them."""
    repo = Mock()
    existing_id = ObjectId()
    repo.find_existing_value.return_value = {"_id": existing_id}
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    statement = _statement(
        {"fiscal_year": 2026, "quarter": 3, "period_date": "2026-06-28"}
    )
    service._create_value_record(ObjectId(), statement, _filing(), dict(ITEM), 999.0)

    # Even though the stored row's period_date differs, the finder (not a
    # period_date-scoped query) decided.
    repo.collection.find_one.assert_not_called()
    repo.collection.insert_one.assert_not_called()


def test_extracted_document_upserts_with_priority_and_updates_dates_and_accession(
    service,
):
    """When a document is extracted from a filing, it always takes priority over existing data,
    updating dates, values, accession numbers, and all other fields."""
    repo = Mock()
    existing_id = ObjectId()
    repo.find_existing_value.return_value = {
        "_id": existing_id,
        "value": 111111.0,
        "accession_number": "acc-0",
        "reporting_period": {
            "fiscal_year": 2026,
            "quarter": 3,
            "period_date": "2026-06-28",
        },
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    result = service._create_value_record(
        ObjectId(), _statement(), _filing(), dict(ITEM), 999.0
    )

    assert result == existing_id
    repo.collection.insert_one.assert_not_called()
    repo.collection.update_one.assert_called_once()
    update = repo.collection.update_one.call_args.args[1]["$set"]
    assert update["value"] == 999.0
    assert update["reporting_period"]["period_date"] == "2026-06-30"
    assert update["accession_number"] == "acc-1"
    assert update["calculated"] is False
    assert update["corrected_from"] == 111111.0
    assert "corrected_at" in update


def test_reload_replaces_the_existing_period_row(service):
    repo = Mock()
    existing_id = ObjectId()
    repo.find_existing_value.return_value = {
        "_id": existing_id,
        "value": 111111.0,
        "accession_number": "acc-0",
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    result = service._create_value_record(
        ObjectId(), _statement(), _filing(), dict(ITEM), 999.0, replace_existing=True
    )

    assert result == existing_id
    repo.collection.insert_one.assert_not_called()  # never a second row for the period
    update = repo.collection.update_one.call_args.args[1]["$set"]
    assert update["value"] == 999.0
    assert update["reporting_period"]["period_date"] == "2026-06-30"
    assert update["accession_number"] == "acc-1"
    assert update["calculated"] is False
    assert update["corrected_from"] == 111111.0
    assert "corrected_at" in update


def test_extracted_document_updates_dates_and_accession_when_value_same(service):
    """When a value is already correct, extracted filing still updates dates, accession, and metadata."""
    repo = Mock()
    existing_id = ObjectId()
    # Existing row already has value 999.0, but with older date 2026-06-28 and older accession acc-0
    repo.find_existing_value.return_value = {
        "_id": existing_id,
        "value": 999.0,
        "accession_number": "acc-0",
        "reporting_period": {
            "fiscal_year": 2026,
            "quarter": 3,
            "period_date": "2026-06-28",
        },
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    item_with_gaps = dict(ITEM)
    item_with_gaps["decimals"] = 2
    item_with_gaps["fact_id"] = "fact-abc"
    item_with_gaps["source"] = "as_reported"

    result = service._create_value_record(
        ObjectId(), _statement(), _filing(), item_with_gaps, 999.0
    )

    assert result == existing_id
    repo.collection.insert_one.assert_not_called()
    update = repo.collection.update_one.call_args.args[1]["$set"]
    # Value is updated without flagging corrected_from
    assert update["value"] == 999.0
    assert "corrected_from" not in update
    # Dates, accession, and fields are updated from the extracted filing
    assert update["accession_number"] == "acc-1"
    assert update["decimals"] == 2
    assert update["fact_id"] == "fact-abc"
    assert update["source"] == "as_reported"
    assert update["form_type"] == "10-Q"
    assert update["statement_type"] == "income"
    assert update["reporting_period"]["period_date"] == "2026-06-30"


def test_reload_dimensional_value_updates_dates_and_accession(service):
    repo = Mock()
    existing_id = ObjectId()
    repo.find_dimensional_existing_value.return_value = {
        "_id": existing_id,
        "value": 500.0,
        "accession_number": "old-acc",
        "reporting_period": {
            "fiscal_year": 2026,
            "quarter": 3,
            "period_date": "2026-06-28",
        },
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    dim_data = {
        "value": 500.0,
        "fact_id": "dim-fact-1",
        "decimals": 0,
    }
    service._create_dimensional_value_record(
        ObjectId(), _statement(), _filing(), dim_data, replace_existing=True
    )

    update = repo.collection.update_one.call_args.args[1]["$set"]
    assert update["value"] == 500.0
    assert "corrected_from" not in update
    assert update["accession_number"] == "acc-1"
    assert update["fact_id"] == "dim-fact-1"
    assert update["decimals"] == 0
    assert update["form_type"] == "10-Q"
    assert update["statement_type"] == "income"
    assert update["reporting_period"]["period_date"] == "2026-06-30"


def test_reload_dimensional_value_corrects_differing_value(service):
    repo = Mock()
    existing_id = ObjectId()
    repo.find_dimensional_existing_value.return_value = {
        "_id": existing_id,
        "value": 450.0,
        "accession_number": "old-acc",
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)

    dim_data = {
        "value": 500.0,
        "fact_id": "dim-fact-2",
        "decimals": 0,
    }
    service._create_dimensional_value_record(
        ObjectId(), _statement(), _filing(), dim_data, replace_existing=True
    )

    update = repo.collection.update_one.call_args.args[1]["$set"]
    assert update["value"] == 500.0
    assert update["corrected_from"] == 450.0
    assert "corrected_at" in update
    assert update["accession_number"] == "acc-1"
    assert update["fact_id"] == "dim-fact-2"


def test_20f_amendment_replaces_annual_value_and_keeps_amendment_provenance(service):
    repo = Mock()
    existing_id = ObjectId()
    repo.find_existing_value.return_value = {
        "_id": existing_id,
        "value": 111.0,
        "accession_number": "original-20f",
    }
    service._get_value_repo_by_form_type = Mock(return_value=repo)
    annual_statement = _statement(
        {"fiscal_year": 2025, "quarter": 4, "period_date": "2025-12-31"}
    )

    result = service._create_value_record(
        ObjectId(),
        annual_statement,
        _filing("20-F/A"),
        dict(ITEM),
        123.0,
        replace_existing=True,
    )

    assert result == existing_id
    repo.find_existing_value.assert_called_once()
    period = repo.find_existing_value.call_args.args[1]
    assert period == {"fiscal_year": 2025, "period_date": "2025-12-31"}
    update = repo.collection.update_one.call_args.args[1]["$set"]
    assert update["value"] == 123.0
    assert update["form_type"] == "20-F/A"
    assert update["accession_number"] == "acc-1"


def test_reload_flag_threads_through_persist_statement_bundle(service, mocker):
    """persist_statement_bundle(replace_existing=True) must reach the writer."""
    captured = {}

    def fake_create(concept_id, statement, filing, item, value, **kwargs):
        captured.update(kwargs)
        return ObjectId()

    service._ensure_company_in_target_from_dict = Mock()
    service._get_or_create_concept = Mock(return_value=ObjectId())
    service._create_value_record = Mock(side_effect=fake_create)
    service._process_dimensional_data_enhanced = Mock()
    service._get_concept_repo_by_form_type = Mock(
        return_value=Mock(find_concept_reference_for_hierarchy=Mock(return_value=None))
    )

    from gotham.domain.statements.models import StatementBundle

    bundle = StatementBundle(
        company_cik="0000320193",
        statement_type="income",
        form_type="10-Q",
        reporting_period={"fiscal_year": 2026, "quarter": 3},
        created_at=datetime.now(tz=timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=[
            {
                "concept": "us-gaap:Revenues",
                "label": "Revenue",
                "value": 999.0,
                "period": "2026-03-29 00:00:00 to 2026-06-27 00:00:00",
                "path": "001",
                "order_key": "a",
                "abstract": False,
            }
        ],
        company_doc={"cik": "0000320193"},
    )

    service.persist_statement_bundle(
        bundle, replace_existing=True, verifier=VerifyEverything()
    )
    assert captured.get("replace_existing") is True


# ── integration: the exact crash class against a real Mongo ─────────────────


def _mongo_db_or_skip(name):
    import os

    from dotenv import load_dotenv
    from pymongo import MongoClient

    load_dotenv(".env")
    uri = os.getenv("MONGODB_URI")
    if not uri:
        pytest.skip("MONGODB_URI not configured")
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=2000)
        client.admin.command("ping")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"MongoDB unavailable: {exc}")
    client.drop_database(name)
    return client, client[name]


def test_conflicting_period_row_no_longer_crashes(mocker):
    """Reproduce the production failure: a same-period row with a different
    period_date plus the unique index must NOT raise DuplicateKeyError."""
    from pymongo import ASCENDING

    from gotham.domain.statements.models import StatementBundle

    client, db = _mongo_db_or_skip("filings_agent_dedup_regression")
    try:
        db["concept_values_quarterly"].create_index(
            [
                ("cik", ASCENDING),
                ("concept_id", ASCENDING),
                ("reporting_period.fiscal_year", ASCENDING),
                ("reporting_period.quarter", ASCENDING),
            ],
            unique=True,
            name="idx_unique_value",
        )
        concept_id = ObjectId()
        db["normalized_concepts_quarterly"].insert_one(
            {
                "_id": concept_id,
                "cik": "0000320193",
                "statement_type": "income",
                "concept": "us-gaap:Revenues",
                "dimension_concept": False,
                "path": "001",
                "order_key": "a",
            }
        )
        db["concept_values_quarterly"].insert_one(
            {
                "cik": "0000320193",
                "concept_id": concept_id,
                "dimension_value": False,
                "statement_type": "income",
                "value": 111111.0,
                "accession_number": "acc-old",
                "reporting_period": {
                    "fiscal_year": 2026,
                    "quarter": 3,
                    "period_date": "2026-06-28",
                },
            }
        )

        # A REAL connection to the throwaway database — mocking the connection
        # here would send the writes to Mock objects and prove nothing.
        from gotham.infrastructure.config.normalization import AppConfig, DatabaseConfig

        import os

        from dotenv import load_dotenv

        load_dotenv(".env")
        config = AppConfig(
            database=DatabaseConfig(
                mongodb_uri=os.environ["MONGODB_URI"],
                database_name="filings_agent_dedup_regression",
            )
        )
        service = FinancialNormalizationService(config)

        def bundle():
            return StatementBundle(
                company_cik="0000320193",
                statement_type="income",
                form_type="10-Q",
                reporting_period={
                    "fiscal_year": 2026,
                    "quarter": 3,
                    "period_date": "2026-06-30",
                },
                created_at=datetime.now(tz=timezone.utc),
                statement_id=ObjectId(),
                filing_id=ObjectId(),
                concepts=[
                    {
                        "concept": "us-gaap:Revenues",
                        "label": "Revenue",
                        "value": 999.0,
                        "period": "2026-03-29 00:00:00 to 2026-06-27 00:00:00",
                        "level": 1,
                        "order": 1,
                        "abstract": False,
                        "path": "001",
                        "order_key": "a",
                    }
                ],
                company_doc={"cik": "0000320193", "name": "Apple Inc."},
            )

        # A) extracted filing bundle: upsert gives priority, properly updating value and dates
        assert service.persist_statement_bundle(bundle()) is True
        assert db["concept_values_quarterly"].count_documents({}) == 1
        assert db["concept_values_quarterly"].find_one({})["value"] == 999.0
        assert (
            db["concept_values_quarterly"].find_one({})["reporting_period"][
                "period_date"
            ]
            == "2026-06-30"
        )

        # B) reload: no crash, the row is REPLACED in place
        assert service.persist_statement_bundle(bundle(), replace_existing=True) is True
        assert db["concept_values_quarterly"].count_documents({}) == 1
        row = db["concept_values_quarterly"].find_one({})
        assert row["value"] == 999.0
        assert row["reporting_period"]["period_date"] == "2026-06-30"

        # C) Existing 8-K record not in the 10-Q has its accession_number and dates aligned to the 10-Q
        other_concept_id = ObjectId()
        db["concept_values_quarterly"].insert_one(
            {
                "cik": "0000320193",
                "concept_id": other_concept_id,
                "statement_type": "income",
                "form_type": "8-K",
                "accession_number": "0000320193-26-000001-8k",
                "value": 123.0,
                "reporting_period": {
                    "fiscal_year": 2026,
                    "quarter": 3,
                    "period_date": "2026-06-28",  # off-by-two dates from preliminary 8-K
                    "end_date": datetime(2026, 6, 28, tzinfo=timezone.utc),
                },
                "earning_data": True,
            }
        )
        b10q = bundle()
        b10q.accession_number = "0000320193-26-000020-10q"
        assert service.persist_statement_bundle(b10q) is True

        # The 8-K row survives (was not deleted/dropped) AND its accession_number & period_date are updated
        row_8k = db["concept_values_quarterly"].find_one(
            {"concept_id": other_concept_id}
        )
        assert row_8k is not None
        assert row_8k["accession_number"] == "0000320193-26-000020-10q"
        assert row_8k["reporting_period"]["period_date"] == "2026-06-30"
        assert row_8k["value"] == 123.0
    finally:
        client.drop_database("filings_agent_dedup_regression")
