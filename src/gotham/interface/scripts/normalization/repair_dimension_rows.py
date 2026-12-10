#!/usr/bin/env python3
"""Clean stored dimensional rows that D-186/D-187 stop creating.

1. Rows on a disclosure axis (concentration risk, related party, ...) are removed
   with their values: they are not part of the statement.
2. Two sibling rows whose members mean the same (``CommercialMember`` and
   ``CommercialOperatingSegmentMember``) are merged into the older one.

In 2 and 3 the duplicate row and its values are removed once its values are on the
kept row. Dry-run by default; ``--apply`` writes. Run ``check_company`` afterwards.

Usage::

    python -m gotham.interface.scripts.normalization.repair_dimension_rows [--apply] [--cik CIK]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter, defaultdict
from typing import Any, Optional

from gotham.domain.concepts.dimension_axes import (
    member_stem,
    only_disclosure_axes,
    real_axes,
    same_member,
)
from gotham.domain.concepts.row_identity import normalize_axis
from gotham.infrastructure.storage.mongo.client import create_mongo_client

_AGGREGATES = frozenset(
    {"operatingsegments", "reportablesegments", "allsegments", "eliminations", "total"}
)

COLLECTIONS = (
    ("normalized_concepts_annual", "concept_values_annual"),
    ("normalized_concepts_quarterly", "concept_values_quarterly"),
)


def _period(v: dict) -> tuple:
    rp = v.get("reporting_period") or {}
    return (rp.get("fiscal_year"), rp.get("quarter"))


def _axis_member(doc: dict) -> Optional[tuple[str, str]]:
    """``(axis token, member)`` of the one real axis of a row, else None. Read from the
    axes, not from the concept name, which can be a wrapper member."""
    real = real_axes(doc.get("dimensions"))
    if len(real) != 1:
        return None
    axis, member = next(iter(real.items()))
    if member_stem(member) in _AGGREGATES:
        return None
    return normalize_axis(axis), member


def _same_breakdown_member(a: dict, b: dict) -> bool:
    """Two rows of one axis whose members are different names for one thing.

    The same member twice is not touched: those rows differ by their other
    context and are kept apart on purpose.
    """
    x, y = _axis_member(a), _axis_member(b)
    if not x or not y or x[0] != y[0] or x[1].lower() == y[1].lower():
        return False
    return same_member(x[1], y[1])


def _move_values(
    db, values_name: str, src: Any, dst: Any, label: str, stats: Counter
) -> None:
    have = {_period(v) for v in db[values_name].find({"concept_id": dst})}
    for v in list(db[values_name].find({"concept_id": src})):
        if _period(v) in have:
            continue
        print(f"      move {label} {_period(v)} = {v.get('value')}")
        stats["values_moved"] += 1
        db[values_name].update_one({"_id": v["_id"]}, {"$set": {"concept_id": dst}})


def repair(db, *, cik: Optional[str] = None, apply: bool = False) -> dict:
    stats: Counter = Counter()
    for concepts_name, values_name in COLLECTIONS:
        q: dict[str, Any] = {"dimension_concept": True}
        if cik:
            q["cik"] = cik
        rows = list(db[concepts_name].find(q))
        gone: set = set()

        for doc in rows:
            if only_disclosure_axes(doc.get("dimensions") or {}):
                stats["disclosure_rows"] += 1
                print(
                    f"  {concepts_name}: drop {doc.get('concept')} on a disclosure axis ({doc.get('path')})"
                )
                gone.add(doc["_id"])
                if apply:
                    db[values_name].delete_many({"concept_id": doc["_id"]})
                    db[concepts_name].delete_one({"_id": doc["_id"]})

        groups: dict[tuple, list[dict]] = defaultdict(list)
        for doc in rows:
            if doc["_id"] in gone:
                continue
            groups[
                (
                    doc.get("cik"),
                    doc.get("statement_type"),
                    doc.get("concept_id"),
                    doc.get("segment_type"),
                    doc.get("parent_header"),
                )
            ].append(doc)

        for docs in groups.values():
            # the row with a real member name is kept; among equals the older one
            docs.sort(
                key=lambda d: (
                    member_stem(d.get("concept")) in _AGGREGATES,
                    str(d["_id"]),
                )
            )
            kept: list[dict] = []
            for doc in docs:
                if str(doc.get("path") or "") in ("", "404", "555"):
                    continue  # unplaced or wrapper rows: not touched
                target = next((k for k in kept if _same_breakdown_member(k, doc)), None)
                if target is None:
                    kept.append(doc)
                    continue
                stats["merged_rows"] += 1
                print(
                    f"  {concepts_name}: merge {doc.get('concept')} ({doc.get('path')}) into {target.get('concept')} ({target.get('path')})"
                )
                if apply:
                    _move_values(
                        db,
                        values_name,
                        doc["_id"],
                        target["_id"],
                        str(doc.get("concept")),
                        stats,
                    )
                    db[values_name].delete_many({"concept_id": doc["_id"]})
                    db[concepts_name].delete_one({"_id": doc["_id"]})
                else:
                    have = {
                        _period(v)
                        for v in db[values_name].find({"concept_id": target["_id"]})
                    }
                    for v in db[values_name].find({"concept_id": doc["_id"]}):
                        if _period(v) not in have:
                            print(f"      would move {_period(v)} = {v.get('value')}")
                            stats["values_moved"] += 1
    return dict(stats)


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument("--cik", default=None, help="limit to one CIK")
    args = parser.parse_args(argv)
    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    print(
        f"{'APPLYING' if args.apply else 'DRY-RUN'} dimension row repair on {db_name}"
    )
    stats = repair(db, cik=args.cik, apply=args.apply)
    print("\nSummary:")
    for key in sorted(stats):
        print(f"  {key:20} {stats[key]}")
    if not args.apply and stats:
        print("\nRe-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
