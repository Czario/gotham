"""Statements written by the real service: rows, line ids and reported names (D-236, D-237)."""

from datetime import datetime, timezone
from unittest.mock import Mock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.statements.models import StatementBundle
from gotham.infrastructure.config.normalization import AppConfig
from tests.support.fake_verifier import VerifyEverything

CIK = "0000000042"
PAYABLE = "us-gaap:AccountsPayableCurrent"
TRADE = "us-gaap:AccountsPayableTradeCurrent"


@pytest.fixture
def db():
    return mongomock.MongoClient()["t"]


@pytest.fixture
def service(mocker, db):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection",
        return_value=Mock(target_db=db),
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    built = FinancialNormalizationService(config)
    built._ensure_company_in_target_from_dict = Mock()
    return built


def _bundle(year, lines, *, statement="balancesheet", quarter=None):
    """``lines``: ``{tag: (label, figure, the year before's figure)}``."""
    end = f"{year}-12-31" if quarter is None else f"{year}-0{3 * quarter}-30"

    def period(y):
        rp = {"fiscal_year": y, "period_date": end.replace(str(year), str(y))}
        return rp if quarter is None else {**rp, "quarter": quarter}

    form = "10-K" if quarter is None else "10-Q"
    ytd = statement == "cashflow" and quarter in (2, 3)
    return StatementBundle(
        company_cik=CIK,
        statement_type=statement,
        form_type=form,
        accession_number=f"acc-{year}-{quarter}",
        filing_date=f"{year + 1}-02-01" if quarter is None else end,
        reporting_period=period(year),
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=[
            {
                "concept": tag,
                "label": label,
                "value": float(now),
                "unit": "USD",
                "period": end,
                "path": f"00{n}",
                "order_key": "a",
                "abstract": False,
            }
            for n, (tag, (label, now, _)) in enumerate(lines.items(), 1)
        ],
        company_doc={"cik": CIK},
        comparative_periods=[
            {
                "target_form_type": form,
                "period_kind": f"ytd_{3 * (quarter or 0)}m"
                if ytd
                else ("annual" if quarter is None else "quarterly"),
                "reporting_period": period(year - 1),
                "concepts": [
                    {"concept": tag, "label": label, "value": float(before)}
                    for tag, (label, _, before) in lines.items()
                    if before is not None
                ],
                "dimensional_facts": [],
            }
        ],
    )


def _load(service, *args, **kwargs):
    assert service.persist_statement_bundle(
        _bundle(*args, **kwargs), verifier=VerifyEverything()
    )
    assert service.last_write_failures == []


def _series(db, cadence="annual"):
    """``{line_id: {year: value}}`` as charts read it."""
    series = {}
    for row in db[f"normalized_concepts_{cadence}"].find({}):
        series[row["line_id"]] = {
            v["reporting_period"]["fiscal_year"]: v["value"]
            for v in db[f"concept_values_{cadence}"].find({"concept_id": row["_id"]})
        }
    return series


def _load_tag_swap(service):
    _load(service, 2022, {PAYABLE: ("Accounts payable", 50, None)})
    _load(
        service,
        2023,
        {
            PAYABLE: ("Accounts payable and accrued liabilities", 90, 80),
            TRADE: ("Trade accounts payable", 55, 50),
        },
    )


def test_a_tag_that_moves_to_another_line_does_not_mix_two_series(service, db):
    _load_tag_swap(service)

    rows = {r["concept"]: r for r in db["normalized_concepts_annual"].find({})}
    series = _series(db)
    assert set(rows) == {PAYABLE, TRADE}
    assert series[rows[TRADE]["line_id"]] == {2022: 50, 2023: 55}
    assert series[rows[PAYABLE]["line_id"]][2023] == 90


def test_line_ids_are_the_same_after_the_stock_is_deleted_and_loaded_again(service, db):
    _load_tag_swap(service)
    before = _series(db)
    for name in ("normalized_concepts_annual", "concept_values_annual"):
        db[name].delete_many({"cik": CIK})
    service.reset_caches()

    _load_tag_swap(service)

    assert _series(db) == before
    assert db["company_lines"].count_documents({"cik": CIK}) == 2


def test_a_quarterly_row_shares_the_line_of_the_annual_row(service, db):
    _load(service, 2022, {PAYABLE: ("Accounts payable", 50, None)})
    _load(service, 2023, {PAYABLE: ("Accounts payable", 52, 50)}, quarter=1)

    assert list(_series(db)) == list(_series(db, "quarterly"))


def test_a_value_keeps_the_name_and_unit_it_was_reported_with(service, db):
    _load_tag_swap(service)

    trade = db["normalized_concepts_annual"].find_one({"concept": TRADE})
    values = {
        v["reporting_period"]["fiscal_year"]: v
        for v in db["concept_values_annual"].find({"concept_id": trade["_id"]})
    }
    assert values[2022]["reported_concept"] == PAYABLE
    assert values[2022]["as_reported"]["reported_label"] == "Accounts payable"
    assert (values[2022]["unit"], values[2022]["currency"]) == ("currency", "USD")
    assert values[2023]["reported_concept"] == TRADE


def test_a_later_name_for_an_unchanged_figure_is_recorded_and_is_no_revision(
    service, db
):
    _load_tag_swap(service)

    trade = db["normalized_concepts_annual"].find_one({"concept": TRADE})
    old = db["concept_values_annual"].find_one(
        {"concept_id": trade["_id"], "reporting_period.fiscal_year": 2022}
    )
    assert [c["reported_concept"] for c in old["concept_changes"]] == [TRADE]
    assert old["concept_changes"][0]["accession_number"] == "acc-2023-None"
    assert old["is_revised"] is False and len(old["revisions"]) == 1


def test_a_renamed_cash_flow_line_still_meets_its_earlier_quarter(service, db):
    """The second quarter is the half year less the first. The last filing loaded here
    is an old one again, whose tag is no longer the name of the row."""
    statement = {"statement": "cashflow"}
    old, new = "co:ShareBuybacks", "us-gaap:PaymentsForRepurchaseOfCommonStock"
    label = "Repurchases of common stock"
    filings = [
        (2022, {old: (label, 10, None)}, 1),
        (2022, {old: (label, 25, None)}, 2),
        (2023, {old: (label, 12, 10)}, 1),
        (2023, {new: (label, 30, 25)}, 2),
        (2022, {old: (label, 25, None)}, 2),
    ]
    for n, (year, lines, quarter) in enumerate(filings):
        if n == 4:
            db["concept_values_quarterly"].delete_many(
                {"reporting_period.fiscal_year": 2022, "reporting_period.quarter": 2}
            )
        bundle = _bundle(year, lines, quarter=quarter, **statement)
        assert service.persist_statement_bundle(bundle, verifier=VerifyEverything())
        accession = bundle.accession_number
        service.quarterly_service.process_company_from_statements(
            CIK,
            [
                {
                    "statement_type": "cashflow",
                    "reporting_period": bundle.reporting_period,
                    "data": bundle.concepts,
                    "_filing_doc": {"form_type": "10-Q", "accession_number": accession},
                    "_rows": service.rows_of_statement[(accession, "cashflow")],
                }
            ],
        )

    (row,) = db["normalized_concepts_quarterly"].find({"concept": {"$in": [old, new]}})
    values = {
        (v["reporting_period"]["fiscal_year"], v["reporting_period"]["quarter"]): v
        for v in db["concept_values_quarterly"].find({"concept_id": row["_id"]})
    }
    assert {k: v["value"] for k, v in values.items()} == {
        (2022, 1): 10,
        (2022, 2): 15,
        (2023, 1): 12,
        (2023, 2): 18,
    }
    assert values[(2023, 1)]["reported_concept"] == old
    assert values[(2023, 2)]["reported_concept"] == new
