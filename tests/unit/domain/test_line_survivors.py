"""Cycle-safe survivor resolution for merged ``company_lines`` ids."""

from __future__ import annotations

from datetime import UTC, datetime

import mongomock

from gotham.domain.concepts.line_survivors import (
    absorbed_ids,
    build_survivor_map,
    load_survivor_map,
    survivor,
)


def _line(line_id: str, target: str | None = None, by: str = "admin") -> dict:
    return {
        "line_id": line_id,
        "merged_into": (
            {"line_id": target, "by": by, "at": datetime.now(UTC)}
            if target is not None
            else None
        ),
    }


def test_single_hop_and_unmerged_lines():
    docs = [_line("A", "B"), _line("B"), _line("C")]
    smap = build_survivor_map(docs)

    assert smap == {"A": "B"}
    assert survivor(smap, "A") == "B"
    assert survivor(smap, "B") == "B"
    assert survivor(smap, "C") == "C"
    assert survivor(smap, "unknown") == "unknown"


def test_multi_hop_chain_resolves_to_final_survivor():
    docs = [_line("A", "B"), _line("B", "C"), _line("C", "D"), _line("D")]
    smap = build_survivor_map(docs)

    assert smap == {"A": "D", "B": "D", "C": "D"}
    assert survivor(smap, "A") == "D"
    assert survivor(smap, "B") == "D"
    assert survivor(smap, "C") == "D"
    assert survivor(smap, "D") == "D"


def test_cycles_and_self_loops_are_ignored_safely():
    docs = [
        _line("A", "B"),
        _line("B", "A"),
        _line("C", "A"),  # tail leading into a cycle
        _line("S", "S"),  # self-loop
        _line("X", "Y"),
        _line("Y"),
    ]
    smap = build_survivor_map(docs)

    assert smap == {"X": "Y"}
    assert survivor(smap, "A") == "A"
    assert survivor(smap, "B") == "B"
    assert survivor(smap, "C") == "C"
    assert survivor(smap, "S") == "S"
    assert survivor(smap, "X") == "Y"


def test_missing_targets_are_not_followed():
    docs = [
        _line("A", "MISSING"),
        _line("B", "C"),
        _line("C", "ALSO_MISSING"),
    ]
    smap = build_survivor_map(docs)

    assert smap == {"B": "C"}
    assert survivor(smap, "A") == "A"
    assert survivor(smap, "B") == "C"
    assert survivor(smap, "C") == "C"


def test_legacy_per_cadence_shape_is_gracefully_ignored():
    docs = [
        {
            "line_id": "A",
            "merged_into": {
                "annual": {"line_id": "B", "by": "admin"},
                "quarterly": None,
            },
        },
        {"line_id": "B", "merged_into": None},
    ]
    assert build_survivor_map(docs) == {}


def test_absorbed_ids_returns_survivor_and_all_absorbed():
    docs = [_line("A", "C"), _line("B", "C"), _line("C"), _line("D", "B"), _line("E")]
    smap = build_survivor_map(docs)

    assert absorbed_ids(smap, "C") == ["C", "A", "B", "D"]
    assert absorbed_ids(smap, "E") == ["E"]
    assert absorbed_ids(smap, "A") == ["A"]


def test_load_survivor_map_reads_company_lines_from_db():
    db = mongomock.MongoClient()["d"]
    db["company_lines"].insert_many(
        [
            {"cik": "0001", **_line("L1", "L2")},
            {"cik": "0001", **_line("L2", "L3")},
            {"cik": "0001", **_line("L3")},
            {"cik": "0002", **_line("O1", "O2")},
            {"cik": "0002", **_line("O2")},
        ]
    )

    assert load_survivor_map(db, "0001") == {"L1": "L3", "L2": "L3"}
    assert load_survivor_map(db, "0002") == {"O1": "O2"}
    assert load_survivor_map(db, "9999") == {}
    assert load_survivor_map(None, "0001") == {}
