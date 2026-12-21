"""One path per row: rows that share one move apart, and nothing changes place (D-240)."""

from gotham.domain.concepts.unique_paths import plan_unique_paths


def _row(_id, path, order_key="a", **fields):
    return {
        "_id": _id,
        "path": path,
        "order_key": order_key,
        "concept": f"us-gaap:{_id}",
        **fields,
    }


def _paths(rows):
    moved = plan_unique_paths(rows)
    return {r["_id"]: moved.get(r["_id"], r)["path"] for r in rows}


def test_rows_with_their_own_path_stay():
    rows = [_row("a", "001"), _row("b", "001.004"), _row("c", "007")]
    assert plan_unique_paths(rows) == {}


def test_rows_sharing_a_path_follow_their_order_key_and_push_the_next_ones():
    rows = [
        _row("next", "002"),
        _row("second", "001", "b"),
        _row("first", "001", "a"),
        _row("far", "009"),
    ]
    assert _paths(rows) == {
        "first": "001",
        "second": "002",
        "next": "003",
        "far": "009",
    }


def test_a_child_goes_with_the_parent_that_owns_it():
    rows = [
        _row("assets", "001", "a"),
        _row("debt", "001", "b"),
        _row("by_id", "001.001", concept_id="debt", dimension_concept=True),
        _row("by_name", "001.001", parent_concept="us-gaap:assets"),
        _row("below", "001.001.001", concept_id="by_id"),
    ]
    assert _paths(rows) == {
        "assets": "001",
        "debt": "002",
        "by_id": "002.001",
        "by_name": "001.001",
        "below": "002.001.001",
    }


def test_a_breakdown_that_names_the_row_above_its_header_goes_there():
    rows = [
        _row("sales", "001", "a"),
        _row("costs", "001", "b"),
        _row("sales_header", "001.001", parent_concept_id="sales"),
        _row("costs_header", "001.001", parent_concept_id="costs"),
        _row("member", "001.001.001", concept_id="costs", dimension_concept=True),
    ]
    assert _paths(rows)["member"] == "002.001.001"


def test_a_child_nobody_claims_stays_where_the_screen_shows_it():
    rows = [_row("b", "001", "b"), _row("a", "001", "a"), _row("child", "001.001")]
    assert _paths(rows) == {"a": "001", "b": "002", "child": "001.001"}


def test_a_gap_in_the_tree_is_not_filled_with_another_row():
    # nothing stands on 001.002, but 001.002.001 hangs below it
    rows = [
        _row("top", "001"),
        _row("a", "001.001", "a"),
        _row("b", "001.001", "b"),
        _row("deep", "001.002.001"),
    ]
    assert _paths(rows) == {
        "top": "001",
        "a": "001.001",
        "b": "001.003",
        "deep": "001.002.001",
    }


def test_unplaced_rows_and_performance_metrics_are_left_alone():
    rows = [
        _row("a", "404"),
        _row("b", "404"),
        _row("c", "002.555"),
        _row("d", "002.555"),
        _row("e", None),
        _row("f", "100.001", concept="system:GrossMargin"),
        _row("x", "099", "a"),
        _row("y", "099", "b"),
    ]
    assert plan_unique_paths(rows) == {"y": {"path": "101", "parent_path": ""}}
