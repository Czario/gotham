"""Quarterly rows that carry each other's line are exchanged (D-266)."""

import mongomock

from gotham.application.normalization.filing_lines import uncross_lines
from gotham.domain.concepts.crossed_lines import RowTags, crossed_lines
from gotham.infrastructure.storage.mongo.company_lines import MongoCompanyLinesRepo

TOTAL, PART = "us-gaap:NonoperatingIncomeExpense", "us-gaap:OtherNonoperatingIncome"
YEARS = [RowTags("a total", "ln_t", (TOTAL,) * 3), RowTags("a part", "ln_p", (PART,))]


def test_a_total_once_filed_as_its_part_gets_its_own_line():
    quarters = [
        RowTags("q total", "ln_p", (PART, *(TOTAL,) * 6)),
        RowTags("q part", "ln_t", (TOTAL,)),
    ]
    assert crossed_lines(YEARS, quarters) == {"q total": "ln_t", "q part": "ln_p"}


def test_a_total_takes_its_line_when_no_other_row_holds_it():
    quarters = [RowTags("q total", "ln_p", (PART, *(TOTAL,) * 5))]
    assert crossed_lines(YEARS, quarters) == {"q total": "ln_t"}
    twice = [RowTags("q total", "ln_p", (PART, PART, *(TOTAL,) * 4))]
    assert crossed_lines(YEARS, twice) == {"q total": "ln_t"}
    part_as_often = [RowTags("q total", "ln_p", (*(PART,) * 3, *(TOTAL,) * 4))]
    assert crossed_lines(YEARS, part_as_often) == {}


def test_lines_at_home_or_without_enough_figures_stay():
    home = [
        RowTags("q total", "ln_t", (TOTAL,) * 6),
        RowTags("q part", "ln_p", (PART,) * 6),
    ]
    few = [
        RowTags("q total", "ln_p", (PART, TOTAL, TOTAL)),
        RowTags("q part", "ln_t", (TOTAL,)),
    ]
    as_often = [
        RowTags("q total", "ln_p", (TOTAL,) * 6),
        RowTags("q part", "ln_t", (TOTAL,) * 5),
    ]
    for quarters in (home, few, as_often):
        assert crossed_lines(YEARS, quarters) == {}


def test_the_rows_of_a_company_are_put_right_and_q4_is_due():
    db = mongomock.MongoClient().db
    base = {"cik": "1", "statement_type": "income"}
    for cadence, row, line, tags in (
        ("annual", "a total", "ln_t", [TOTAL] * 3),
        ("annual", "a part", "ln_p", [PART] * 3),
        ("quarterly", "q total", "ln_p", [PART, *[TOTAL] * 6]),
        ("quarterly", "q part", "ln_t", [TOTAL]),
    ):
        db[f"normalized_concepts_{cadence}"].insert_one(
            {**base, "_id": row, "line_id": line, "concept": TOTAL}
        )
        db[f"concept_values_{cadence}"].insert_many(
            {**base, "concept_id": row, "value": 1.0, "reported_concept": t}
            for t in tags
        )
    db.company_lines.insert_many([{**base, "line_id": i} for i in ("ln_t", "ln_p")])

    assert uncross_lines(MongoCompanyLinesRepo(db), "1") == 2

    line_of = {r["_id"]: r["line_id"] for r in db.normalized_concepts_quarterly.find()}
    assert line_of == {"q total": "ln_t", "q part": "ln_p"}
    assert db.company_lines.count_documents({"q4_due": True}) == 2
    assert uncross_lines(MongoCompanyLinesRepo(db), "1") == 0
