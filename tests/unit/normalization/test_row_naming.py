"""One module names every merged row (D-213)."""

from __future__ import annotations

import mongomock

from gotham.application.normalization.row_naming import (
    apply_names,
    incoming_is_newer,
    name_updates,
    period_span,
    row_is_newer,
)


def _db():
    db = mongomock.MongoClient()["t"]
    return db.concepts, db.values


def _value(values, row_id, *days):
    for day in days:
        values.insert_one(
            {"concept_id": row_id, "reporting_period": {"period_date": day}}
        )


def test_the_span_of_a_row_is_its_first_and_last_period():
    _, values = _db()
    _value(values, 1, "2021-12-31", "2020-12-31", "2022-12-31")
    assert period_span(values, 1) == ("2020-12-31", "2022-12-31")
    assert period_span(values, 2) == (None, None)
    assert period_span(None, 1) == (None, None)


def test_an_incoming_fact_is_newer_only_when_it_ends_after_the_row():
    _, values = _db()
    _value(values, 1, "2022-12-31")
    assert incoming_is_newer(values, 1, "2023-12-31")
    assert not incoming_is_newer(values, 1, "2022-12-31")  # one filing, two names
    assert not incoming_is_newer(values, 1, "2020-12-31")
    assert incoming_is_newer(values, 1, None)
    assert incoming_is_newer(values, 9, "2020-12-31")  # an empty row: first write


def test_the_row_with_the_later_periods_is_the_newer_one():
    _, values = _db()
    _value(values, "old", "2020-12-31", "2021-12-31")
    _value(values, "new", "2022-12-31")
    assert row_is_newer(values, "old", "new")
    assert not row_is_newer(values, "new", "old")


def test_the_newest_names_the_row_and_the_old_concept_becomes_an_alias():
    stored = {
        "concept": "x:CloudRevenue",
        "label": "Cloud Revenue",
        "aliases": ["x:Old"],
    }
    other = {
        "concept": "x:IntelligentCloudRevenue",
        "label": "Intelligent Cloud Revenue",
    }
    assert name_updates(stored, other, True) == {
        "concept": "x:IntelligentCloudRevenue",
        "label": "Intelligent Cloud Revenue",
        "aliases": ["x:Old", "x:CloudRevenue"],
    }
    # an older fact never renames the row; its name is only remembered
    assert name_updates(stored, other, False) == {
        "aliases": ["x:Old", "x:IntelligentCloudRevenue"]
    }


def test_nothing_is_written_when_nothing_changes():
    concepts, _ = _db()
    row = {"concept": "x:A", "label": "A", "aliases": ["x:B"]}
    concepts.insert_one({"_id": 1, **row})
    assert apply_names(concepts, 1, row, {"concept": "x:B", "label": "B"}, False) == {}
    assert name_updates(row, dict(row), True) == {}


def test_apply_names_writes_only_the_changed_fields():
    concepts, _ = _db()
    row = {"concept": "x:A", "label": "A"}
    concepts.insert_one({"_id": 1, **row, "path": "001"})
    apply_names(concepts, 1, row, {"concept": "x:C", "label": "C"}, True)
    doc = concepts.find_one({"_id": 1})
    assert (doc["concept"], doc["label"], doc["aliases"], doc["path"]) == (
        "x:C",
        "C",
        ["x:A"],
        "001",
    )
