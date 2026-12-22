"""The last step of a load gives a line id to the rows earlier steps added (D-236)."""

import mongomock

from gotham.application.filings.steps.company import make_company_lines_node


def _db():
    db = mongomock.MongoClient()["t"]
    for cadence in ("annual", "quarterly"):
        db[f"normalized_concepts_{cadence}"].insert_one(
            {"cik": "1", "statement_type": "income", "concept": "us-gaap:Revenues"}
        )
    return db


def test_rows_without_an_id_get_one_and_both_cadences_share_it():
    db = _db()

    state = make_company_lines_node(db)({"cik": "1", "status": "signs_aligned"})

    ids = {
        db[f"normalized_concepts_{cadence}"].find_one()["line_id"]
        for cadence in ("annual", "quarterly")
    }
    assert ids == {db["company_lines"].find_one()["line_id"]}
    assert state["company_lines"] == {"new": 2, "semantic_linked": 0, "moved": 0}


def test_a_failure_does_not_stop_the_load():
    class Broken:
        def __getitem__(self, name):
            raise RuntimeError("database is gone")

    state = make_company_lines_node(Broken())({"cik": "1", "status": "signs_aligned"})

    assert state["company_lines"] == {"error": "database is gone"}


def test_without_a_company_there_is_nothing_to_do():
    assert "company_lines" not in make_company_lines_node(_db())({"status": "x"})


def test_rows_that_share_a_path_are_moved_apart():
    db = _db()
    annual = db["normalized_concepts_annual"]
    annual.delete_many({})
    for concept, order_key in (("us-gaap:B", "b"), ("us-gaap:A", "a")):
        annual.insert_one(
            {
                "cik": "1",
                "statement_type": "income",
                "concept": concept,
                "path": "001",
                "order_key": order_key,
            }
        )

    state = make_company_lines_node(db)({"cik": "1", "status": "signs_aligned"})

    assert state["company_lines"]["moved"] == 1
    assert {r["concept"]: r["path"] for r in annual.find()} == {
        "us-gaap:A": "001",
        "us-gaap:B": "002",
    }
