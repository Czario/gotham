"""``--fill-aliases`` records every name a stored filing used, and writes nothing else (D-231)."""

from types import SimpleNamespace
from unittest.mock import Mock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.revisions.backfill import (
    summarize_alias_results,
)
from gotham.application.normalization.service import FinancialNormalizationService
from gotham.infrastructure.config.normalization import AppConfig
from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

CIK = "0001652044"
STORED = "us-gaap:OperatingExpenses"
LABEL = "Total operating expenses"


@pytest.fixture
def world(mocker):
    db = mongomock.MongoClient()["t"]
    row_id = ObjectId()
    db.concepts.insert_one(
        {
            "_id": row_id,
            "cik": CIK,
            "statement_type": "income",
            "dimension_concept": False,
            "concept": STORED,
            "label": LABEL,
            "path": "004",
            "order_key": "d",
        }
    )
    db.values.insert_one(
        {"concept_id": row_id, "reporting_period": {"period_date": "2023-12-31"}}
    )
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    service = FinancialNormalizationService(config)
    repo = ConceptRepository(Mock(target_db=db), "concepts")
    mocker.patch.object(service, "_get_concept_repo_by_form_type", return_value=repo)
    mocker.patch.object(
        service, "_get_value_repo_by_form_type", return_value=Mock(collection=db.values)
    )
    return service, db, row_id


def _bundle(primary=(), comparative=()):
    return SimpleNamespace(
        company_cik=CIK,
        statement_type="income",
        form_type="10-K",
        accession_number="0001-25-000009",
        concepts=[
            {"concept": c, "label": LABEL, "period": p, "end_date": p}
            for c, p in primary
        ],
        comparative_periods=[
            {
                "target_form_type": "10-K",
                "concepts": [{"concept": c, "label": LABEL, "period": p}],
            }
            for c, p in comparative
        ],
    )


def _row(db, row_id):
    return db.concepts.find_one({"_id": row_id})


def test_an_older_name_becomes_an_alias_and_the_row_keeps_its_name(world):
    service, db, row_id = world
    got = service.record_bundle_aliases(
        _bundle(comparative=[("us-gaap:CostsAndExpenses", "2021-12-31")])
    )
    assert [g["action"] for g in got] == ["named"]
    row = _row(db, row_id)
    assert row["concept"] == STORED and row["aliases"] == ["us-gaap:CostsAndExpenses"]


def test_a_newer_name_names_the_row_and_the_stored_name_becomes_an_alias(world):
    service, db, row_id = world
    service.record_bundle_aliases(_bundle(primary=[("system:OpEx", "2024-12-31")]))
    row = _row(db, row_id)
    assert row["concept"] == "system:OpEx" and row["aliases"] == [STORED]


def test_the_history_says_which_filing_reported_which_name_for_which_periods(world):
    service, db, row_id = world
    service.record_bundle_aliases(
        _bundle(
            primary=[(STORED, "2024-12-31")],
            comparative=[("us-gaap:CostsAndExpenses", "2021-12-31")],
        )
    )
    history = {h["concept"]: h for h in _row(db, row_id)["name_history"]}
    assert history[STORED]["last_period"] == "2024-12-31"
    assert history[STORED]["last_accession"] == "0001-25-000009"
    old = history["us-gaap:CostsAndExpenses"]
    assert (old["first_period"], old["last_period"]) == ("2021-12-31", "2021-12-31")
    assert old["source"] == "filing"


def test_a_label_never_changes(world):
    service, db, row_id = world
    bundle = _bundle(primary=[("system:OpEx", "2024-12-31")])
    bundle.concepts[0]["label"] = "Operating costs, newest wording"
    service.record_bundle_aliases(bundle)
    assert _row(db, row_id)["label"] == LABEL


def test_a_line_with_no_stored_row_is_reported_and_creates_nothing(world):
    service, db, _ = world
    got = service.record_bundle_aliases(
        _bundle(primary=[("custom:Brand", "2024-12-31")])
    )
    assert got == [{"concept": "custom:Brand", "action": "unmatched"}]
    assert db.concepts.count_documents({}) == 1


def test_it_writes_no_value_and_a_second_run_changes_nothing(world):
    service, db, row_id = world
    bundle = _bundle(
        primary=[(STORED, "2024-12-31")],
        comparative=[("us-gaap:CostsAndExpenses", "2021-12-31")],
    )
    service.record_bundle_aliases(bundle)
    after = _row(db, row_id)
    again = service.record_bundle_aliases(bundle)
    assert [g["action"] for g in again] == ["known", "known"]
    assert _row(db, row_id) == after
    assert db.values.count_documents({}) == 1


def test_the_summary_counts_rows_known_lines_and_unmatched_names():
    summary = summarize_alias_results(
        [
            {"concept": "a", "action": "named", "row": "1"},
            {"concept": "b", "action": "named", "row": "1"},
            {"concept": "c", "action": "known"},
            {"concept": "d", "action": "unmatched"},
            {"concept": "d", "action": "unmatched"},
        ]
    )
    assert summary["rows_named"] == 1 and summary["known"] == 1
    assert summary["unmatched"] == ["d"]


def test_the_walk_records_names_without_downloading_html_or_persisting_values():
    from unittest.mock import MagicMock

    from gotham.application.normalization.revisions.backfill import (
        backfill_revised_values_for_company,
    )

    fake_db = {
        "normalized_concepts_quarterly": MagicMock(
            find_one=MagicMock(return_value={"_id": 1})
        ),
        "normalized_concepts_annual": MagicMock(
            find_one=MagicMock(return_value={"_id": 1})
        ),
    }
    app = MagicMock()
    app._norm_service.db_connection.target_db = fake_db
    app.target_fiscal_year = None
    app.target_fiscal_quarter = None
    app.latest = False
    app.target_forms = ["10-K"]
    app.target_statement = None
    app.sec_client.get_company_submissions.return_value = (
        {"cik": "1"},
        [
            {
                "form": "10-K",
                "accessionNumber": "a-1",
                "filingDate": "2024-02-01",
                "reportDate": "2023-12-31",
            }
        ],
    )
    app._extract_statements.return_value = {
        "statements": {"income": {"x": 1}},
        "reporting_period": {},
    }
    app._validate_statement_has_data.return_value = True
    app._norm_service.record_bundle_aliases.return_value = [
        {"concept": "a", "action": "named", "row": "1"}
    ]
    res = backfill_revised_values_for_company(
        app, "0001", ticker="T", aliases_only=True
    )
    assert res["filings_scanned"] == 1
    assert res["aliases"]["rows_named"] == 1
    app._norm_service.record_bundle_aliases.assert_called_once()
    app._norm_service.persist_statement_bundle.assert_not_called()
    app.sec_client.download_html_filing.assert_not_called()
