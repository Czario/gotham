"""Wrong breakdown links are put right by a load and by the script (D-345)."""

import json

import mongomock
import pytest

from gotham.application.filings.steps.company import make_company_lines_node
from gotham.interface.scripts.normalization import settle_breakdown_links as script

CIK = "0000000001"


@pytest.fixture
def db():
    db = mongomock.MongoClient()["t"]
    for name, path, value, link in (
        ("revenue", "001", 100, None),
        ("cloud", "001.001", 20, "costs"),
        ("costs", "002", 60, None),
    ):
        member = name == "cloud"
        db["normalized_concepts_quarterly"].insert_one(
            {
                "_id": name,
                "cik": CIK,
                "statement_type": "income",
                "concept": f"co:{name}",
                "path": path,
                "line_id": name,
                "dimension_concept": member,
            }
        )
        db["company_lines"].insert_one(
            {
                "line_id": name,
                "cik": CIK,
                "statement_type": "income",
                "dimension": member,
                "concepts": [f"co:{name}"],
                "breakdown_of": link,
                "merged_into": None,
                "first_period": {"annual": None, "quarterly": "2026-03-31"},
            }
        )
        db["concept_values_quarterly"].insert_one(
            {
                "cik": CIK,
                "concept_id": name,
                "value": value,
                "dimension_value": member,
                "reporting_period": {"fiscal_year": 2026, "quarter": 1},
            }
        )
    return db


def _link(db):
    return db["company_lines"].find_one({"line_id": "cloud"})["breakdown_of"]


def test_a_load_ends_with_the_right_link_and_the_next_one_changes_nothing(db):
    node = make_company_lines_node(db)

    assert node({"cik": CIK})["company_lines"]["relinked"] == 1
    assert _link(db) == "revenue"
    assert db["company_lines"].find_one({"line_id": "cloud"})["concepts"] == [
        "co:cloud"
    ]
    assert "relinked" not in node({"cik": CIK})["company_lines"]


def test_the_script_writes_only_with_apply(db, monkeypatch, tmp_path, capsys):
    report = tmp_path / "links.json"
    monkeypatch.setattr(script, "create_mongo_client", lambda *_, **__: {"t": db})
    monkeypatch.setenv("DATABASE_NAME", "t")

    assert script.main(["--report", str(report)]) == 0
    assert _link(db) == "costs"
    assert json.loads(report.read_text()) == {
        CIK: {"cloud": {"breakdown_of": "revenue", "was": "costs"}}
    }
    assert "Nothing written" in capsys.readouterr().out

    script.main(["--apply"])
    assert _link(db) == "revenue"


def test_a_frozen_company_is_left_alone(db):
    db["freeze_states"].insert_one({"scope": {"cik": CIK}})

    assert script.run(db, apply=True) == ({}, [CIK])
    assert _link(db) == "costs"
