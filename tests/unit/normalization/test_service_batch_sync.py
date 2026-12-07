"""The batch sync of ``FinancialNormalizationService``: company copy, statement
processing through the tracker, and accession-number backfill."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.service import FinancialNormalizationService

CIK = "0000000001"


@pytest.fixture
def service(mocker):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    mocker.patch(
        "gotham.infrastructure.storage.mongo.processing_tracker.DatabaseTracker"
    )
    svc = FinancialNormalizationService(SimpleNamespace(database=MagicMock()))
    svc.company_repo = MagicMock()
    svc.filing_repo = MagicMock()
    db = mongomock.MongoClient()["d"]
    svc.financial_repo = SimpleNamespace(collection=db["statements"])
    svc.annual_value_repo = SimpleNamespace(collection=db["annual"])
    svc.quarterly_value_repo = SimpleNamespace(collection=db["quarterly"])
    return svc


def _company(cik, name="Acme"):
    return SimpleNamespace(cik=cik, name=name)


def _summary():
    return SimpleNamespace(
        total_companies=2, processed_companies=1, overall_percentage=50.0
    )


def test_normalize_data_processes_each_company_then_backfills(service):
    tracker = service.db_tracker
    tracker.get_processing_summary.return_value = _summary()
    tracker.get_companies_to_process.return_value = ["1", "2", "3"]
    tracker.get_unprocessed_statements_for_company.side_effect = lambda cik: (
        ["s"] if cik == "1" else []
    )
    service.company_repo.target_collection.find.return_value = [{"cik": "9"}]
    service._copy_companies = MagicMock()
    service._process_company_statements_with_tracker = MagicMock()
    synced = []

    def sync(cik):
        synced.append(cik)
        if cik == "2":
            raise RuntimeError("boom")
        return {"updated_count": 1}

    service._sync_missing_accession_numbers = sync
    service.normalize_data()

    service._process_company_statements_with_tracker.assert_called_once_with("1", ["s"])
    assert sorted(synced) == ["1", "2", "3", "9"]  # one failure does not stop it
    tracker.close.assert_called_once()
    service.db_connection.close.assert_called_once()


def test_normalize_data_with_nothing_to_do_and_a_failing_copy(service):
    tracker = service.db_tracker
    tracker.get_processing_summary.return_value = _summary()
    tracker.get_companies_to_process.return_value = []
    service.company_repo.target_collection.find.return_value = []
    service._copy_companies = MagicMock()
    service.normalize_data()
    tracker.get_unprocessed_statements_for_company.assert_not_called()

    service._copy_companies = MagicMock(side_effect=RuntimeError("no source"))
    with pytest.raises(RuntimeError, match="no source"):
        service.normalize_data()
    assert tracker.close.call_count == 2  # closed on failure too


def test_copy_companies_inserts_only_missing_ones_and_survives_errors(service):
    repo = service.company_repo
    repo.find_all_source.return_value = [_company("1"), _company("2"), _company("3")]
    repo.find_by_cik_target.side_effect = [None, {"cik": "2"}, RuntimeError("x")]
    service._copy_companies()
    repo.insert_target.assert_called_once()
    repo.find_by_cik_target.side_effect = [{"cik": "1"}] * 3
    service._copy_companies()
    repo.insert_target.assert_called_once()


def test_ensure_company_in_target(service):
    repo = service.company_repo
    repo.find_by_cik_target.return_value = {"cik": CIK}
    service._ensure_company_in_target(CIK)
    repo.insert_target.assert_not_called()

    repo.find_by_cik_target.return_value = None
    repo.find_all_source.return_value = [_company("other"), _company(CIK)]
    service._ensure_company_in_target(CIK)
    repo.insert_target.assert_called_once()

    repo.find_all_source.return_value = []
    service._ensure_company_in_target(CIK)  # unknown company: only a warning
    repo.find_by_cik_target.side_effect = RuntimeError("down")
    service._ensure_company_in_target(CIK)  # never raises
    repo.insert_target.assert_called_once()


def test_statements_are_processed_and_marked_one_failure_at_a_time(service):
    statements = [SimpleNamespace(id=i, filing_id=i) for i in range(6)]
    service._ensure_company_in_target = MagicMock()
    service.filing_repo.find_by_id.side_effect = lambda i: (
        None if i == 0 else SimpleNamespace(id=i)
    )

    def process(statement, filing):
        if statement.id == 1:
            raise ValueError("bad statement")

    service._process_financial_statement_with_filing = process
    service.db_tracker.get_company_status.return_value = SimpleNamespace(
        processing_percentage=80.0
    )
    service._process_company_statements_with_tracker(CIK, statements)
    marked = [
        c.args[0].id for c in service.db_tracker.mark_statement_processed.call_args_list
    ]
    assert marked == [0, 2, 3, 4, 5]


def test_accession_numbers_are_backfilled_from_the_statement_filing(service):
    period = {"fiscal_year": 2025, "period_date": "2025-12-31"}
    filing_id = ObjectId()
    service.financial_repo.collection.insert_many(
        [
            {
                "cik": CIK,
                "statement_type": "income",
                "reporting_period": period,
                "filing_id": filing_id,
            },
            {"cik": CIK, "statement_type": "income", "reporting_period": "legacy"},
        ]
    )
    service.filing_repo.find_by_id.return_value = SimpleNamespace(
        accession_number="A-1"
    )
    annual = service.annual_value_repo.collection
    annual.insert_many(
        [
            {"cik": CIK, "statement_type": "income", "reporting_period": period},
            {"cik": CIK, "statement_type": "cashflow", "reporting_period": period},
            {"cik": CIK, "statement_type": "income", "reporting_period": None},
        ]
    )
    stats = service._sync_missing_accession_numbers(CIK)
    assert stats == {"checked_count": 3, "updated_count": 1}
    assert annual.find_one({"accession_number": "A-1"})["statement_type"] == "income"

    service.annual_value_repo = SimpleNamespace(collection=None)  # broken store
    assert service._sync_missing_accession_numbers(CIK)["updated_count"] == 0


def test_period_report_comes_from_the_quarterly_service(service):
    service.quarterly_service = MagicMock()
    service.generate_period_report(CIK, 2025)
    service.quarterly_service.generate_period_report.assert_called_once_with(CIK, 2025)


def test_unknown_form_types_default_to_the_annual_repositories(service):
    assert service._get_value_repo_by_form_type("8-K") is service.annual_value_repo
    assert service._get_concept_repo_by_form_type("8-K") is service.annual_concept_repo
    assert service._get_value_repo_by_form_type("10-Q") is service.quarterly_value_repo
