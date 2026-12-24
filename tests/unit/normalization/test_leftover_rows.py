"""The end of a load joins split rows and removes emptied ones (D-260)."""

import mongomock

from gotham.application.normalization.duplicate_breakdowns import (
    merge_duplicate_breakdowns,
)

CIK = "0000000001"
EPS = "us-gaap:EarningsPerShareDiluted"


def _row(db, concept, path, **more):
    doc = {
        "cik": CIK,
        "statement_type": "income",
        "concept": concept,
        "label": more.pop("label", concept),
        "path": path,
        **more,
    }
    return db.normalized_concepts_annual.insert_one(doc).inserted_id


def _value(db, row, year, value, tag=None):
    db.concept_values_annual.insert_one(
        {
            "cik": CIK,
            "concept_id": row,
            "value": value,
            "reporting_period": {"fiscal_year": year},
            "reported_concept": tag,
        }
    )


def _class_a(db, path):
    return _row(
        db,
        "us-gaap:CommonClassAMember",
        path,
        dimension_concept=True,
        concept_name=EPS,
        dimension_signature="statementclassofstock=us-gaap:commonclassamember",
    )


def _paths(db):
    return sorted(r["path"] for r in db.normalized_concepts_annual.find({}))


def test_a_member_under_the_wrong_line_joins_its_own_and_the_header_goes():
    db = mongomock.MongoClient().db
    basic = _row(db, "us-gaap:EarningsPerShareBasic", "001")
    _value(db, basic, 2020, 1.0)
    _row(db, "custom:EpsSegmentation", "001.001", abstract=True)
    wrong = _class_a(db, "001.001.001")
    _value(db, wrong, 2012, 0.01)
    _value(db, _row(db, EPS, "002", line_id="ln"), 2020, 1.0)
    right = _class_a(db, "002.001")
    _value(db, right, 2020, 1.0)

    stats = merge_duplicate_breakdowns(db, CIK, llm=None)

    assert stats == {"rows_merged": 1, "values_moved": 1, "empty_rows_removed": 1}
    assert _paths(db) == ["001", "002", "002.001"]
    assert db.concept_values_annual.count_documents({"concept_id": right}) == 2


def test_a_split_line_is_joined_and_its_fourth_quarter_calculated_again():
    db = mongomock.MongoClient().db
    db.company_lines.insert_many(
        [{"cik": CIK, "line_id": "one"}, {"cik": CIK, "line_id": "two"}]
    )
    tag = "us-gaap:DeferredIncomeTaxExpenseBenefit"
    big = _row(db, tag, "001", label="Deferred taxes", line_id="one")
    small = _row(db, tag, "002", label="Deferred taxes", line_id="two")
    for year in (2020, 2021):
        _value(db, big, year, 5.0, tag)
    _value(db, small, 2019, 4.0, tag)
    _row(db, "404-parked", "404")

    merge_duplicate_breakdowns(db, CIK, llm=None)

    assert _paths(db) == ["001", "404"]
    assert db.company_lines.count_documents({"q4_due": True}) == 2


def test_an_emptied_cell_keeps_its_row():
    db = mongomock.MongoClient().db
    row = _row(db, "x:Merged", "001")
    _value(db, row, 2020, None, "x:Merged")
    _value(db, _row(db, "x:Total", "002"), 2020, 5.0, "x:Merged")

    merge_duplicate_breakdowns(db, CIK, llm=None)

    assert _paths(db) == ["001", "002"]
