"""``split_adjusted`` beside the filed share figures of a company (D-344)."""

from datetime import datetime

import mongomock
import pytest

from gotham.application.filings.steps.company import make_stock_splits_node
from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from gotham.infrastructure.storage.mongo.stock_splits import MongoStockSplitsRepo
from gotham.application.normalization.stock_splits import adjust_company_for_splits
from gotham.interface.scripts.normalization import adjust_stock_splits as script

CIK = "0000000001"
EPS = "us-gaap:EarningsPerShareDiluted"
SHARES = "us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding"
PROFIT = "us-gaap:NetIncomeLoss"


def _split(db, day, ratio):
    db["stock_splits"].insert_one(
        {"cik": CIK, "ticker": "X", "date": day, "ratio": ratio}
    )


@pytest.fixture
def db():
    db = mongomock.MongoClient()["t"]
    db["companies"].insert_one({"cik": CIK, "ticker_symbol": "X"})
    _split(db, datetime(2024, 6, 10), 10.0)
    for concept in (EPS, SHARES, PROFIT):
        db["normalized_concepts_annual"].insert_one(
            {
                "_id": concept,
                "cik": CIK,
                "statement_type": "income",
                "concept": concept,
                "line_id": concept,
            }
        )
    db["normalized_concepts_annual"].insert_one(
        {
            "_id": "class A",
            "cik": CIK,
            "statement_type": "income",
            "concept": "us-gaap:CommonClassAMember",
            "concept_name": EPS,
            "dimension_concept": True,
        }
    )
    for year, filed, figures in (
        (2022, 22, {EPS: 3.85, SHARES: 2535, PROFIT: 9752, "class A": 3.9}),
        (2025, 25, {EPS: 2.94, SHARES: 24804, PROFIT: 72880, "class A": 2.9}),
    ):
        for concept, value in figures.items():
            db["concept_values_annual"].insert_one(
                {
                    "_id": f"{concept} {year}",
                    "cik": CIK,
                    "concept_id": concept,
                    "statement_type": "income",
                    "value": value,
                    "accession_number": f"0000000001-{filed}-000001",
                    "reporting_period": {
                        "fiscal_year": year,
                        "end_date": datetime(year, 1, 30),
                    },
                }
            )
    return db


def _value(db, key):
    return db["concept_values_annual"].find_one({"_id": key})


def test_the_adjusted_figure_goes_beside_the_filed_one(db):
    adjust_company_for_splits(MongoStockSplitsRepo(db), CIK)

    stored = _value(db, f"{EPS} 2022")
    assert stored["value"] == 3.85
    assert stored["split_adjusted"] == {
        "value": 0.385,
        "factor": 10.0,
        "status": "adjusted",
        "splits": [{"date": "2024-06-10", "ratio": 10.0, "label": "10-for-1"}],
    }
    assert _value(db, f"{SHARES} 2022")["split_adjusted"]["value"] == 25350
    assert _value(db, "class A 2022")["split_adjusted"]["value"] == 0.39
    # money, and periods after the last split
    for key in (f"{PROFIT} 2022", f"{EPS} 2025", "class A 2025"):
        assert "split_adjusted" not in _value(db, key)
    assert db["companies"].find_one()["stock_splits"] == [
        {"date": "2024-06-10", "ratio": 10.0, "label": "10-for-1", "in_figures": True}
    ]


def test_a_second_run_changes_nothing_and_a_new_split_everything(db):
    repo = MongoStockSplitsRepo(db)
    assert adjust_company_for_splits(repo, CIK).counts()["changed"] == 3
    assert adjust_company_for_splits(repo, CIK).counts()["changed"] == 0

    _split(db, datetime(2026, 1, 5), 2.0)
    adjust_company_for_splits(repo, CIK)
    assert _value(db, f"{EPS} 2022")["split_adjusted"]["value"] == 0.1925
    assert _value(db, f"{EPS} 2025")["split_adjusted"]["value"] == 1.47

    db["stock_splits"].delete_many({})
    adjust_company_for_splits(repo, CIK)
    assert "split_adjusted" not in _value(db, f"{EPS} 2022")
    assert "stock_splits" not in db["companies"].find_one()


def test_a_revised_figure_counts_as_of_the_filing_that_revised_it(db):
    db["concept_values_annual"].update_one(
        {"_id": f"{EPS} 2022"},
        {
            "$set": {
                "value": 0.39,
                "revised_info": {
                    "revised_by_accession": "0000000001-25-000001",
                    "revised_filing_date": "2025-02-26",
                },
            }
        },
    )
    adjust_company_for_splits(MongoStockSplitsRepo(db), CIK)
    record = _value(db, f"{EPS} 2022")["split_adjusted"]
    assert (record["value"], record["status"]) == (0.39, "not_needed")


def test_the_step_of_a_load_writes_it_and_never_stops_the_load(db):
    state = make_stock_splits_node(db)({"cik": CIK, "status": "metrics_given"})
    assert state["stock_splits"]["adjusted"] == 3
    assert state["status"] == "splits_adjusted"
    assert make_stock_splits_node(None)({"cik": CIK})["status"] == "splits_adjusted"

    class Broken:
        def __getitem__(self, name):
            raise RuntimeError("database is gone")

    state = make_stock_splits_node(Broken())({"cik": CIK, "status": "failed"})
    assert state["stock_splits"] == {"error": "database is gone"}
    assert state["status"] == "failed"


def test_the_script_is_a_dry_run_and_leaves_frozen_companies(db, monkeypatch, capsys):
    monkeypatch.setattr(script, "create_mongo_client", lambda *a, **k: {"t": db})
    monkeypatch.setenv("DATABASE_NAME", "t")

    assert script.main(["--show"]) == 0
    out = capsys.readouterr().out
    assert "2022: 3.85 -> 0.385 (x10)" in out and "Nothing written" in out
    assert "split_adjusted" not in _value(db, f"{EPS} 2022")

    db["freeze_states"].insert_one({"scope": {"cik": CIK}})
    script.main(["--apply"])
    assert f"Frozen, left alone: {CIK}" in capsys.readouterr().out
    assert "split_adjusted" not in _value(db, f"{EPS} 2022")

    db["freeze_states"].delete_many({})
    script.main(["--apply"])
    assert _value(db, f"{EPS} 2022")["split_adjusted"]["value"] == 0.385


def test_q4_shares_and_eps_use_the_known_split(db):
    """A three-for-two split in the year: only Q1 was filed before it."""
    db["stock_splits"].delete_many({})
    _split(db, datetime(2023, 5, 15), 1.5)
    for concept in (EPS, SHARES, PROFIT):
        row = db["normalized_concepts_annual"].find_one({"_id": concept})
        db["normalized_concepts_quarterly"].insert_one(row)
    year = {EPS: 4.0, SHARES: 150, PROFIT: 600}
    quarters = {EPS: (1.5, 1, 1), SHARES: (100, 150, 150), PROFIT: (150, 150, 150)}
    ends = (datetime(2023, 3, 31), datetime(2023, 6, 30), datetime(2023, 9, 30))
    for concept, value in year.items():
        base = {
            "cik": CIK,
            "concept_id": concept,
            "statement_type": "income",
            "dimension_value": False,
        }
        period = {"fiscal_year": 2023, "end_date": datetime(2023, 12, 31)}
        db["concept_values_annual"].insert_one(
            base | {"value": value, "reporting_period": period}
        )
        for quarter, (figure, end) in enumerate(
            zip(quarters[concept], ends, strict=True), 1
        ):
            period = {"fiscal_year": 2023, "quarter": quarter, "end_date": end}
            db["concept_values_quarterly"].insert_one(
                base | {"value": figure, "reporting_period": period}
            )

    auto_calculate_q4_for_fiscal_year(db, CIK, 2023)

    fourth = {
        v["concept_id"]: v["value"]
        for v in db["concept_values_quarterly"].find({"reporting_period.quarter": 4})
    }
    assert fourth == {EPS: 1.0, SHARES: 150, PROFIT: 150}
