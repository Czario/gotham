"""The one-time move of chart themes from metric names to metric keys (D-242)."""

from __future__ import annotations

import mongomock
import pytest

from gotham.interface.scripts.normalization.migrate_theme_metrics import (
    THEME_BACKUP,
    migrate,
)


@pytest.fixture
def db():
    db = mongomock.MongoClient()["d"]

    def mapping(key, label, *old):
        return {"metric_key": key, "standard_label": label, "other_labels": list(old)}

    db["concepts_standard_mapping"].insert_many(
        [
            mapping("revenue", "Total Revenues", "Revenue", "Shared"),
            mapping("income_tax", "Income Tax Expense (Benefit)", "Provision"),
            mapping("net_income", "Net Income (Loss)", "Shared"),
        ]
    )
    return db


def _convert(db, **theme):
    _id = db["bi_theme"].insert_one(theme).inserted_id
    result = migrate(db, apply=True)
    return db["bi_theme"].find_one({"_id": _id}, {"_id": 0}), result


def test_every_place_a_name_is_used_gets_the_key(db):
    theme, _ = _convert(
        db,
        name="t",
        nodes={"Revenue": {"color": "r"}, "Net Income (Loss)": {}, "pm:margin": {}},
        series={"Income Tax": {"color": "t"}},
        links=[
            {
                "sourceStandardLabel": "Revenue",
                "targetStandardLabel": "Net Income (Loss)",
            }
        ],
        ribbons=[
            {
                "fromStandardLabel": "Revenue",
                "toStandardLabel": "Income Tax",
                "opacity": 1,
            }
        ],
        layout={
            "nodeWidth": 5,
            "nodePositions": {"Revenue": {"column": 1}},
            "nodeAnchors": {"Revenue": {"x": 1, "y": 2}},
        },
    )

    assert theme == {
        "name": "t",
        "nodes": {"revenue": {"color": "r"}, "net_income": {}, "pm:margin": {}},
        "series": {"income_tax": {"color": "t"}},
        "links": [{"sourceMetricKey": "revenue", "targetMetricKey": "net_income"}],
        "ribbons": [
            {"fromMetricKey": "revenue", "toMetricKey": "income_tax", "opacity": 1}
        ],
        "layout": {
            "nodeWidth": 5,
            "nodePositions": {"revenue": {"column": 1}},
            "nodeAnchors": {"revenue": {"x": 1, "y": 2}},
        },
    }


def test_a_name_nobody_knows_or_two_metrics_had_stays_and_is_listed(db):
    theme, (_, unknown) = _convert(db, nodes={"iPhone": {"a": 1}, "Shared": {"a": 2}})

    assert theme["nodes"] == {"iPhone": {"a": 1}, "Shared": {"a": 2}}
    assert unknown == {"iPhone": 1, "Shared": 1}


def test_of_two_names_for_one_metric_the_one_that_applies_today_wins(db):
    nodes = {"Provision": {"a": 1}, "Income Tax Expense (Benefit)": {"a": 2}}
    links = [
        {"sourceStandardLabel": "Revenue", "targetStandardLabel": name}
        for name in nodes
    ] + [
        {
            "sourceStandardLabel": "Provision",
            "targetStandardLabel": "Income Tax Expense (Benefit)",
        }
    ]

    theme, _ = _convert(db, nodes=nodes, links=links)

    assert theme["nodes"] == {"Provision": {"a": 1}, "income_tax": {"a": 2}}
    assert theme["links"] == [
        {"sourceMetricKey": "revenue", "targetMetricKey": "income_tax"},
        # nothing is dropped, but a metric never flows twice or into itself
        {
            "sourceMetricKey": "Revenue",
            "targetMetricKey": "Income Tax Expense (Benefit)",
        },
        {
            "sourceMetricKey": "Provision",
            "targetMetricKey": "Income Tax Expense (Benefit)",
        },
    ]


def test_a_dry_run_writes_nothing_and_a_second_run_changes_nothing(db):
    nodes = {"Provision": {"a": 1}, "Income Tax": {"a": 2}, "Revenue": {}}
    links = [{"sourceStandardLabel": "Revenue", "targetStandardLabel": "Income Tax"}]
    original = {"_id": 1, "nodes": nodes, "links": links * 2}
    db["bi_theme"].insert_one(original)

    stats, _ = migrate(db)
    assert stats == {"themes": 1, "themes_changed": 1}
    assert db["bi_theme"].find_one() == original
    assert THEME_BACKUP not in db.list_collection_names()

    migrate(db, apply=True)
    after = db["bi_theme"].find_one()
    stats, _ = migrate(db, apply=True)
    assert stats["themes_changed"] == 0
    assert db["bi_theme"].find_one() == after
    assert db[THEME_BACKUP].find_one()["original"] == original


def test_it_works_even_without_legacy_concepts_standard_mapping(db):
    db["concepts_standard_mapping"].delete_many({})
    db["bi_theme"].insert_one(
        {"_id": 1, "nodes": {"Revenue": {"color": "r"}, "Operating Income": {}}}
    )

    stats, unknown = migrate(db, apply=True)
    assert stats == {"themes": 1, "themes_changed": 1}
    assert unknown == {}
    theme = db["bi_theme"].find_one({"_id": 1})
    assert theme["nodes"] == {"revenue": {"color": "r"}, "operating_income": {}}


def test_it_ignores_legacy_mapping_docs_without_metric_key(db):
    db["concepts_standard_mapping"].insert_one({"standard_label": "Old style"})
    stats, _ = migrate(db)
    assert stats["themes"] == 0
