"""The load gives the lines of a company their metric keys (D-244)."""

import mongomock

from gotham.application.filings.steps.company import make_metric_keys_node
from gotham.interface.scripts.normalization.give_metric_keys import run


def _db(cik="1"):
    db = mongomock.MongoClient()["t"]
    rows = (
        (
            "ln_part",
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            20e6,
        ),
        ("ln_all", "us-gaap:Revenues", 100e6),
        ("ln_cost", "us-gaap:CostOfRevenue", 60e6),
        ("ln_gross", "us-gaap:GrossProfit", 40e6),
        ("ln_margin", "system:GrossMargin", 40.0),
    )
    for place, (line_id, concept, value) in enumerate(rows):
        row = db["normalized_concepts_annual"].insert_one(
            {
                "cik": cik,
                "statement_type": "income",
                "concept": concept,
                "label": concept.split(":")[1],
                "path": f"00{place}",
                "line_id": line_id,
            }
        )
        db["concept_values_annual"].insert_one(
            {
                "cik": cik,
                "concept_id": row.inserted_id,
                "statement_type": "income",
                "value": value,
                "reporting_period": {"fiscal_year": 2024},
            }
        )
        db["company_lines"].insert_one(
            {
                "cik": cik,
                "line_id": line_id,
                "statement_type": "income",
                "metrics": {"goodwill": {"by": "rule"}},
            }
        )
    return db


def _metrics(db):
    return {
        line["line_id"]: sorted(line["metrics"])
        for line in db["company_lines"].find({"metrics": {"$exists": True}})
    }


def test_the_lines_get_their_keys_and_stale_ones_go():
    db = _db()

    state = make_metric_keys_node(db)({"cik": "1", "status": "lines_kept"})

    assert _metrics(db) == {
        "ln_all": ["revenue"],
        "ln_cost": ["cost_of_revenue"],
        "ln_gross": ["gross_profit"],
    }
    assert state["metric_keys"] == {"lines": 3, "review": []}


def test_a_failure_does_not_stop_the_load():
    class Broken:
        def __getitem__(self, name):
            raise RuntimeError("database is gone")

    state = make_metric_keys_node(Broken())({"cik": "1", "status": "lines_kept"})

    assert state["metric_keys"] == {"error": "database is gone"}


def test_without_a_company_there_is_nothing_to_do():
    assert "metric_keys" not in make_metric_keys_node(_db())({"status": "x"})


def test_the_script_writes_only_when_told_and_never_a_frozen_company():
    db = _db()
    before = list(db["company_lines"].find())

    counts, report, frozen = run(db)
    assert counts["revenue"]["proven"] == 1
    assert set(report["1"]["metrics"]) == {"ln_all", "ln_cost", "ln_gross"}
    assert frozen == []
    assert list(db["company_lines"].find()) == before

    db["freeze_states"].insert_one({"scope": {"cik": "1", "level": "stock"}})
    assert run(db, apply=True)[2] == ["1"]
    assert list(db["company_lines"].find()) == before

    db["freeze_states"].delete_many({})
    run(db, apply=True)
    assert set(_metrics(db)) == {"ln_all", "ln_cost", "ln_gross"}


def test_an_answer_of_an_admin_outlives_the_next_load():
    db = _db()
    reviews = db["metric_reviews"]
    reviews.insert_many(
        [
            {
                "cik": "1",
                "metric_key": key,
                "periods": ["2024"],
                "latest": True,
                "candidates": [],
                **answer,
            }
            for key, answer in (
                ("goodwill", {"answer": {"by": "admin", "line_ids": []}}),
                ("inventory", {}),
            )
        ]
    )

    make_metric_keys_node(db)({"cik": "1", "status": "lines_kept"})

    kept = {r["metric_key"]: r for r in reviews.find()}
    assert "inventory" not in kept
    assert kept["goodwill"]["periods"] == []
    assert kept["goodwill"]["answer"]["by"] == "admin"
