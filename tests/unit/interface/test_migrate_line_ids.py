"""The one-time move to line ids: rows, admin merges, charts and paths (D-241)."""

from __future__ import annotations

from copy import deepcopy

import mongomock
import pytest
from bson import ObjectId
from mongomock.collection import BulkOperationBuilder

from gotham.interface.scripts.normalization.migrate_line_ids import (
    migrate,
    require_writable,
    verify,
)

CIK = "0000000001"
SALES, COSTS, EU, US = (ObjectId() for _ in range(4))


def _row(_id, concept, path, order_key, **fields):
    return {
        "_id": _id,
        "cik": CIK,
        "statement_type": "income",
        "concept": concept,
        "label": concept.split(":")[1],
        "path": path,
        "order_key": order_key,
        **fields,
    }


def _value(row_id, accession, day):
    return {
        "cik": CIK,
        "concept_id": row_id,
        "accession_number": accession,
        "reporting_period": {"end_date": day},
        "value": 1,
    }


@pytest.fixture(autouse=True)
def bulk_writes_in_mongomock(monkeypatch):
    """pymongo passes ``sort`` to every bulk update; mongomock does not know it yet."""
    add_update = BulkOperationBuilder.add_update

    def without_sort(self, *args, sort=None, **kwargs):
        assert sort is None
        return add_update(self, *args, **kwargs)

    monkeypatch.setattr(BulkOperationBuilder, "add_update", without_sort)


@pytest.fixture
def db():
    db = mongomock.MongoClient()["d"]
    member = {"dimension_concept": True, "dimension_signature": "geo=x:EuMember"}
    db["normalized_concepts_quarterly"].insert_many(
        [
            _row(
                SALES,
                "us-gaap:Revenues",
                "001",
                "a",
                aliases=["x:OldSales"],
                parent_path="",
                parent_concept=None,
                parent_concept_id=None,
            ),
            _row(COSTS, "us-gaap:CostOfRevenue", "002", "a", hide=True),
            _row(EU, "x:EuMember", "001.001", "a", concept_id=SALES, **member),
            _row(US, "x:EuMember", "002.001", "b", concept_id=COSTS, **member),
        ]
    )
    db["concept_values_quarterly"].insert_many(
        [
            _value(SALES, "A-21", "2020-03-31"),  # a comparative of the first filing
            _value(SALES, "A-21", "2021-03-31"),
            _value(SALES, "A-22", "2022-03-31"),
        ]
    )
    db["concept_merge_aliases"].insert_one(
        {
            "cik": CIK,
            "statementType": "income",
            "sourceConcept": "x:OldSales",
            "sourceConceptId": ObjectId(),
            "targetConcept": "us-gaap:Revenues",
            "targetConceptId": SALES,
        }
    )
    return db


def _chart(db, **fields):
    chart = {
        "_id": ObjectId(),
        "cik": CIK,
        "statement_type": "income",
        "periodType": "quarterly",
        "chartType": "Treemap Chart",
        "settings": {},
        **fields,
    }
    db["bi_charts"].insert_one(deepcopy(chart))
    return chart["_id"]


def _line_ids(db):
    return {r["_id"]: r["line_id"] for r in db["normalized_concepts_quarterly"].find()}


def test_a_dry_run_writes_nothing(db):
    _chart(db, selectedConcepts=["us-gaap:Revenues"])
    before = {n: list(db[n].find()) for n in db.list_collection_names()}

    stats, _ = migrate(db)

    assert stats["rows_given_an_id"] == 4
    assert {n: list(db[n].find()) for n in db.list_collection_names()} == before


def test_rows_get_lines_that_remember_what_an_admin_did(db):
    migrate(db, apply=True)

    rows = {r["_id"]: r for r in db["normalized_concepts_quarterly"].find()}
    lines = {line["line_id"]: line for line in db["company_lines"].find()}
    sales, costs = (lines[rows[i]["line_id"]] for i in (SALES, COSTS))
    assert costs["hidden"]["quarterly"] is True
    assert sales["first_period"]["quarterly"] == "2021-03-31"
    assert "merged_line_ids" not in rows[SALES]
    for retired in ("parent_path", "parent_concept", "parent_concept_id", "concept_id"):
        assert retired not in rows[SALES]
        assert retired not in rows[EU]
        assert retired not in rows[US]
    merged_lines = [
        line
        for line in lines.values()
        if (line.get("merged_into") or {}).get("line_id") == sales["line_id"]
    ]
    assert len(merged_lines) == 1
    merged = merged_lines[0]
    assert merged["concepts"] == ["x:OldSales"]
    assert merged["merged_into"]["line_id"] == sales["line_id"]
    assert merged["merged_into"]["by"] == "admin"
    assert merged["merged_into"]["at"] is not None
    assert "x:OldSales" in sales["concepts"]
    assert "us-gaap:Revenues" in sales["concepts"]
    # one path per row, and each slice goes with the line it splits
    paths = {i: r["path"] for i, r in rows.items()}
    assert paths == {SALES: "001", COSTS: "002", EU: "001.001", US: "002.001"}


def _merge(source, target_id):
    return {"cik": CIK, "sourceConcept": source, "targetConceptId": target_id}


def test_a_segment_merged_into_the_line_it_splits_is_a_breakdown_of_it(db):
    # one member was under both lines, and an admin merged it into each
    db["concept_merge_aliases"].insert_many(
        [_merge("x:AllMember", SALES), _merge("x:AllMember", COSTS)]
    )

    migrate(db, apply=True)

    rows = {r["_id"]: r for r in db["normalized_concepts_quarterly"].find()}
    by_lid = {r["line_id"]: r for r in rows.values()}
    lines = [
        line
        for line in db["company_lines"].find({"concepts": "x:AllMember"})
        if line.get("dimension") is True
    ]
    assert len(lines) == 2
    for line in lines:
        target_lid = line["merged_into"]["line_id"]
        row = by_lid[target_lid]
        assert line["dimension"] is True
        assert line["breakdown_of"] == row["line_id"]
        assert "merged_line_ids" not in row


def test_a_chart_points_at_the_rows_it_showed(db):
    selected = [
        {"concept": "x:OldSales", "path": "001", "orderKey": "a"},
        {"concept": "YoY Growth-us-gaap:Revenues", "path": "001", "orderKey": "a"},
        {"concept": "x:EuMember", "path": "002.001", "orderKey": "b"},
        {"concept": "x:Gone", "path": "009", "orderKey": "z"},
    ]
    chart = _chart(db, selectedConcepts=selected, selectedRowIds=["1"])

    stats, report = migrate(db, apply=True)

    ids = _line_ids(db)
    saved = db["bi_charts"].find_one({"_id": chart})
    assert saved["selectedLines"] == [
        {"line_id": ids[SALES]},
        {"line_id": ids[SALES], "derived": "YoY Growth"},
        {"line_id": ids[US]},
    ]
    assert "selectedConcepts" not in saved and "selectedRowIds" not in saved
    assert stats["charts_to_fix_by_hand"] == 1
    assert report[0]["not_found"] == ["x:Gone"]
    backup = db["bi_charts_before_line_ids"].find_one({"_id": chart})
    assert backup["original"]["selectedConcepts"] == selected


def test_sankey_nodes_get_lines_and_unknown_ones_keep_their_name(db):
    nodes = [
        {"nodeKey": "n1", "concept": "us-gaap:Revenues", "path": "001"},
        # two rows have this member; the line it splits tells which
        {
            "nodeKey": "n2",
            "concept": "x:EuMember",
            "path": "777",
            "lineConcept": "us-gaap:Revenues",
            "label": "Europe",
        },
        {"nodeKey": "n3", "concept": "x:EuMember", "path": "777", "label": "Which?"},
        {"nodeKey": "n4", "concept": "", "label": "To pick"},
    ]
    links = [{"source": "n1", "target": "n2"}]
    settings = {"sankeyNodeBindings": nodes, "sankeyLinks": links}
    chart = _chart(db, settings=settings)

    migrate(db, apply=True)

    ids = _line_ids(db)
    saved = db["bi_charts"].find_one({"_id": chart})["settings"]
    assert saved["sankeyNodeBindings"] == [
        {"nodeKey": "n1", "line_id": ids[SALES], "label": "Revenues"},
        {"nodeKey": "n2", "line_id": ids[EU], "label": "Europe"},
        {"nodeKey": "n3", "line_id": "", "label": "Which?"},
        {"nodeKey": "n4", "line_id": "", "label": "To pick"},
    ]
    assert saved["sankeyLinks"] == links


def test_a_margin_saved_under_the_name_the_app_made_up_finds_its_row(db):
    margin = ObjectId()
    db["normalized_concepts_quarterly"].insert_one(
        _row(margin, "system:GrossMargin", "100.001", "z")
    )
    chart = _chart(db, selectedConcepts=["gross-margin-system:GrossProfit"])

    migrate(db, apply=True)

    saved = db["bi_charts"].find_one({"_id": chart})
    assert saved["selectedLines"] == [{"line_id": _line_ids(db)[margin]}]


def test_a_chart_from_before_node_bindings_is_left_and_reported(db):
    links = [{"source": "Sales", "target": "Costs"}]
    chart = _chart(db, settings={"sankeyLinks": links}, selectedConcepts=["x:A"])

    stats, report = migrate(db, apply=True)

    assert stats["charts_with_links_but_no_nodes"] == 1
    assert report[0]["skipped"]
    assert db["bi_charts"].find_one({"_id": chart})["selectedConcepts"] == ["x:A"]


def test_a_second_run_changes_nothing(db):
    db["concept_merge_aliases"].insert_many(
        [_merge("x:AllMember", SALES), _merge("x:AllMember", COSTS)]
    )
    _chart(db, selectedConcepts=["us-gaap:Revenues"])
    migrate(db, apply=True)
    after = {n: list(db[n].find()) for n in db.list_collection_names()}

    stats, _ = migrate(db, apply=True)

    assert {n: list(db[n].find()) for n in db.list_collection_names()} == after
    assert not stats["rows_given_an_id"] and not stats["rows_moved"]


def test_a_frozen_company_is_left_alone(db):
    db["freeze_states"].insert_one({"scope": {"level": "stock", "cik": CIK}})

    stats, report = migrate(db, apply=True)

    assert stats["companies_frozen"] == 1
    assert report == [{"cik": CIK, "skipped": "frozen"}]
    assert db["company_lines"].count_documents({}) == 0


def test_verify_finds_what_a_run_leaves_wrong_and_passes_a_clean_one(db):
    selected = [{"concept": "us-gaap:Revenues", "path": "001", "orderKey": "a"}]
    _chart(db, selectedConcepts=selected)
    assert verify(db)[0], "rows without lines before the run"

    migrate(db, apply=True)
    assert verify(db)[0] == []

    db["bi_charts"].update_one({}, {"$set": {"selectedLines": [{"line_id": "gone"}]}})
    problems, _ = verify(db)
    assert problems == ["1 chart entries point at a line that does not exist"]

    db["freeze_states"].insert_one({"scope": {"level": "stock", "cik": CIK}})
    assert verify(db)[0] == []


def test_legacy_merged_into_and_row_merged_line_ids_are_migrated_and_unset():
    db = mongomock.MongoClient()["d"]
    surv_id = ObjectId()
    db["normalized_concepts_annual"].insert_one(
        _row(
            surv_id,
            "us-gaap:Revenues",
            "001",
            "a",
            line_id="ln_surv",
            merged_line_ids=["ln_old_row"],
        )
    )
    db["company_lines"].insert_many(
        [
            {
                "line_id": "ln_surv",
                "cik": CIK,
                "statement_type": "income",
                "dimension": False,
                "concepts": ["us-gaap:Revenues"],
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": {"annual": None, "quarterly": None},
                "first_period": {"annual": None, "quarterly": None},
            },
            {
                "line_id": "ln_old_cadence",
                "cik": CIK,
                "statement_type": "income",
                "dimension": False,
                "concepts": ["co:LegacyRev"],
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": {
                    "annual": {"line_id": "ln_surv", "by": "admin"},
                    "quarterly": None,
                },
                "first_period": {"annual": None, "quarterly": None},
            },
            {
                "line_id": "ln_old_row",
                "cik": CIK,
                "statement_type": "income",
                "dimension": False,
                "concepts": ["co:RowMergedRev"],
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": None,
                "first_period": {"annual": None, "quarterly": None},
            },
        ]
    )

    migrate(db, apply=True)

    row = db["normalized_concepts_annual"].find_one({"_id": surv_id})
    assert "merged_line_ids" not in row
    assert row["line_id"] == "ln_surv"

    surv = db["company_lines"].find_one({"line_id": "ln_surv"})
    assert surv["merged_into"] is None
    assert set(surv["concepts"]) == {
        "us-gaap:Revenues",
        "co:LegacyRev",
        "co:RowMergedRev",
    }

    old_cad = db["company_lines"].find_one({"line_id": "ln_old_cadence"})
    assert old_cad["merged_into"]["line_id"] == "ln_surv"
    assert old_cad["merged_into"]["by"] == "admin"

    old_row = db["company_lines"].find_one({"line_id": "ln_old_row"})
    assert old_row["merged_into"]["line_id"] == "ln_surv"

    # company_lines docs are never deleted
    assert db["company_lines"].count_documents({}) == 3
    assert verify(db)[0] == []


def test_verify_catches_merged_line_ids_legacy_shape_missing_target_and_cycles(db):
    migrate(db, apply=True)
    assert verify(db)[0] == []

    # 1. Leftover merged_line_ids on a row
    db["normalized_concepts_quarterly"].update_one(
        {"_id": SALES}, {"$set": {"merged_line_ids": ["ln_x"]}}
    )
    problems, _ = verify(db)
    assert any("merged_line_ids" in p for p in problems)
    db["normalized_concepts_quarterly"].update_one(
        {"_id": SALES}, {"$unset": {"merged_line_ids": ""}}
    )

    # 1b. Leftover parent_path / parent_concept / parent_concept_id on a row
    for retired_field in ("parent_path", "parent_concept", "parent_concept_id"):
        db["normalized_concepts_quarterly"].update_one(
            {"_id": SALES}, {"$set": {retired_field: "legacy"}}
        )
        problems, _ = verify(db)
        assert any(
            "parent_path/parent_concept/parent_concept_id" in p for p in problems
        )
        db["normalized_concepts_quarterly"].update_one(
            {"_id": SALES}, {"$unset": {retired_field: ""}}
        )

    # 2. Legacy per-cadence merged_into on company_lines
    db["company_lines"].insert_one(
        {
            "line_id": "ln_legacy",
            "cik": CIK,
            "merged_into": {"annual": None, "quarterly": None},
        }
    )
    problems, _ = verify(db)
    assert any("legacy per-cadence merged_into" in p for p in problems)
    db["company_lines"].delete_one({"line_id": "ln_legacy"})

    # 3. Missing target in merged_into
    db["company_lines"].insert_one(
        {
            "line_id": "ln_dangling",
            "cik": CIK,
            "merged_into": {"line_id": "ln_does_not_exist", "by": "admin"},
        }
    )
    problems, _ = verify(db)
    assert any("missing line_id" in p for p in problems)
    db["company_lines"].delete_one({"line_id": "ln_dangling"})

    # 4. Cycle in merged_into
    db["company_lines"].insert_many(
        [
            {
                "line_id": "ln_cyc1",
                "cik": CIK,
                "merged_into": {"line_id": "ln_cyc2", "by": "admin"},
            },
            {
                "line_id": "ln_cyc2",
                "cik": CIK,
                "merged_into": {"line_id": "ln_cyc1", "by": "admin"},
            },
        ]
    )
    problems, _ = verify(db)
    assert any("cycle in merged_into" in p for p in problems)


def test_opposite_cadence_merge_cycle_is_broken_in_favor_of_annual_owner():
    db = mongomock.MongoClient()["d"]
    annual_id = ObjectId()
    quarterly_id = ObjectId()
    db["normalized_concepts_annual"].insert_one(
        _row(annual_id, "us-gaap:NetIncomeLoss", "001", "a", line_id="ln_a")
    )
    db["normalized_concepts_quarterly"].insert_one(
        _row(quarterly_id, "us-gaap:ProfitLoss", "001", "a", line_id="ln_b")
    )
    db["company_lines"].insert_many(
        [
            {
                "line_id": "ln_a",
                "cik": CIK,
                "statement_type": "income",
                "dimension": False,
                "concepts": ["us-gaap:NetIncomeLoss"],
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": {
                    "annual": None,
                    "quarterly": {"line_id": "ln_b", "by": "admin"},
                },
                "first_period": {"annual": None, "quarterly": None},
            },
            {
                "line_id": "ln_b",
                "cik": CIK,
                "statement_type": "income",
                "dimension": False,
                "concepts": ["us-gaap:ProfitLoss"],
                "hidden": {"annual": False, "quarterly": False},
                "merged_into": {
                    "annual": {"line_id": "ln_a", "by": "admin"},
                    "quarterly": None,
                },
                "first_period": {"annual": None, "quarterly": None},
            },
        ]
    )

    stats, _ = migrate(db, apply=True)

    assert stats["merge_cycles_broken"] == 1
    assert db["company_lines"].find_one({"line_id": "ln_a"})["merged_into"] is None
    assert (
        db["company_lines"].find_one({"line_id": "ln_b"})["merged_into"]["line_id"]
        == "ln_a"
    )
    assert set(db["company_lines"].find_one({"line_id": "ln_a"})["concepts"]) == {
        "us-gaap:NetIncomeLoss",
        "us-gaap:ProfitLoss",
    }
    assert (
        db["normalized_concepts_quarterly"].find_one({"_id": quarterly_id})["line_id"]
        == "ln_a"
    )
    assert verify(db)[0] == []


def test_a_report_in_a_missing_folder_is_refused_before_the_run(tmp_path):
    require_writable(str(tmp_path / "report.json"))
    require_writable(None)
    with pytest.raises(SystemExit, match="does not exist"):
        require_writable(str(tmp_path / "missing" / "report.json"))
