"""The last step of a load gives a line id to the rows earlier steps added (D-236)."""

import mongomock

from gotham.application.filings.steps.company import (
    make_align_signs_node,
    make_company_lines_node,
)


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
    assert state["company_lines"] == {
        "new": 2,
        "uncrossed": 0,
        "semantic_linked": 0,
        "moved": 0,
    }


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


def _split_line_db():
    """One line with an annual and a quarterly id, and no Q4 yet."""
    db = mongomock.MongoClient()["t"]
    a_id = (
        db["normalized_concepts_annual"]
        .insert_one(
            {
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "co:NewCustomRev",
                "label": "Revenue",
                "path": "001",
                "line_id": "ln_a_rev",
            }
        )
        .inserted_id
    )
    q_id = (
        db["normalized_concepts_quarterly"]
        .insert_one(
            {
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "co:NewCustomRev",
                "label": "Revenue",
                "path": "001",
                "line_id": "ln_q_rev",
            }
        )
        .inserted_id
    )
    db["company_lines"].insert_many(
        [
            {
                "line_id": "ln_a_rev",
                "cik": "0001321655",
                "statement_type": "income",
                "dimension": False,
                "concepts": ["co:NewCustomRev"],
                "breakdown_of": None,
                "header": None,
                "slice": None,
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": None,
                "first_period": {"annual": "2024-12-31", "quarterly": None},
            },
            {
                "line_id": "ln_q_rev",
                "cik": "0001321655",
                "statement_type": "income",
                "dimension": False,
                "concepts": ["co:OldCustomRev", "co:NewCustomRev"],
                "breakdown_of": None,
                "header": None,
                "slice": None,
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": None,
                "first_period": {"annual": None, "quarterly": "2024-03-31"},
            },
        ]
    )
    db["concept_values_annual"].insert_one(
        {
            "cik": "0001321655",
            "statement_type": "income",
            "concept_id": a_id,
            "dimension_value": False,
            "value": 1000.0,
            "reporting_period": {
                "fiscal_year": 2024,
                "period_date": "2024-12-31",
                "end_date": "2024-12-31",
                "form_type": "10-K",
            },
        }
    )
    for q_num, val in ((1, 200.0), (2, 220.0), (3, 250.0)):
        db["concept_values_quarterly"].insert_one(
            {
                "cik": "0001321655",
                "statement_type": "income",
                "concept_id": q_id,
                "dimension_value": False,
                "value": val,
                "reporting_period": {
                    "fiscal_year": 2024,
                    "quarter": q_num,
                    "period_date": f"2024-0{q_num * 3}-30",
                    "end_date": f"2024-0{q_num * 3}-30",
                    "form_type": "10-Q",
                },
            }
        )
    return db, q_id


def _q4(db, q_id):
    return db["concept_values_quarterly"].find_one(
        {"cik": "0001321655", "concept_id": q_id, "reporting_period.quarter": 4}
    )


def test_newly_unified_cross_cadence_line_recalculates_q4_in_align_signs_step():
    db, q_id = _split_line_db()

    state = make_company_lines_node(db)(
        {"cik": "0001321655", "status": "breakdowns_merged"}
    )
    assert state["company_lines"]["unified_line_ids"] == ["ln_a_rev"]

    state = make_align_signs_node(db)(state)
    q4_doc = _q4(db, q_id)
    assert q4_doc is not None
    assert q4_doc["value"] == 330.0
    assert q4_doc["source"] == "auto_q4_from_annual"


def test_a_line_unified_while_a_filing_was_saved_gets_its_q4_too():
    """D-250: the save of a filing unifies the line, so the company step finds nothing new."""
    from gotham.application.normalization.filing_lines import keep_company_lines
    from gotham.application.normalization.runtime import runtime

    db, q_id = _split_line_db()
    repo = runtime().company_lines(db)
    keep_company_lines(repo, "0001321655", "income", "quarterly", "2024-09-30")
    assert db["company_lines"].count_documents({"q4_due": True}) == 1

    state = make_company_lines_node(db)({"cik": "0001321655", "status": "x"})
    assert "unified_line_ids" not in state["company_lines"]
    state = make_align_signs_node(db)(state)

    assert _q4(db, q_id)["value"] == 330.0
    assert state["sign_alignment"]["q4_recomputed"] == 1
    # once is enough
    assert db["company_lines"].count_documents({"q4_due": {"$exists": True}}) == 0
    again = make_align_signs_node(db)({"cik": "0001321655", "status": "x"})
    assert "q4_recomputed" not in again["sign_alignment"]


def test_a_failed_q4_calculation_stays_due(monkeypatch):
    from gotham.application.filings.steps import company
    from gotham.application.normalization.filing_lines import keep_company_lines
    from gotham.application.normalization.runtime import runtime

    db, q_id = _split_line_db()
    repo = runtime().company_lines(db)
    keep_company_lines(repo, "0001321655", "income", "quarterly", "2024-09-30")

    def broken(*args):
        raise RuntimeError("connection lost")

    with monkeypatch.context() as patch:
        patch.setattr(company, "_recalculate_q4_for_unified_lines", broken)
        state = make_align_signs_node(db)({"cik": "0001321655", "status": "x"})
    assert state["sign_alignment"] == {"error": "connection lost"}

    make_align_signs_node(db)({"cik": "0001321655", "status": "x"})
    assert _q4(db, q_id)["value"] == 330.0


def test_a_link_that_cannot_be_written_is_logged(caplog):
    from gotham.application.normalization.filing_lines import keep_company_lines
    from gotham.application.normalization.runtime import runtime

    db, _ = _split_line_db()
    repo = runtime().company_lines(db)

    def refuse(*args):
        raise RuntimeError("the company is frozen")

    repo.move_row = refuse
    keep_company_lines(repo, "0001321655", "income", "quarterly", "2024-09-30")
    assert "the company is frozen" in caplog.text


def test_batches_without_an_answer_are_in_the_step_result(monkeypatch):
    from gotham.application.normalization import semantic_line_links

    def link(repo, cik, *, unified_out, stats_out):
        stats_out["semantic_failed_batches"] = 2
        return 0

    monkeypatch.setattr(semantic_line_links, "link_semantic_cadence_lines", link)
    state = make_company_lines_node(_db())({"cik": "1", "status": "x"})
    assert state["company_lines"]["semantic_failed_batches"] == 2
