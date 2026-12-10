#!/usr/bin/env python3
"""Remove aliases that merge two net income measures (D-184).

``NetIncomeLoss`` (attributable to the company) and ``ProfitLoss`` (including
non-controlling interest) are different lines that often share a label. An older
run could store one as an alias of the other's row, so every later fact for the
alias landed on the wrong row (the annual ``ProfitLoss`` row then held the
attributable figure and no ``NetIncomeLoss`` annual or Q4 existed).

For each concept row whose ``aliases`` name another net income measure this
removes that alias and lists the periods stored on the row. Those values may
belong to the other measure: reload the filing (Replace) for the years listed.

Dry-run by default; pass ``--apply`` to write.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.repair_net_income_aliases [--apply] [--cik CIK]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from typing import Any, Optional

from gotham.domain.concepts.canonical import are_distinct_net_income
from gotham.infrastructure.storage.mongo.client import create_mongo_client

COLLECTIONS = (
    ("normalized_concepts_annual", "concept_values_annual"),
    ("normalized_concepts_quarterly", "concept_values_quarterly"),
)


def _periods(db, values_name: str, concept_id: Any) -> str:
    out = []
    for v in db[values_name].find({"concept_id": concept_id}):
        rp = v.get("reporting_period") or {}
        q = rp.get("quarter")
        out.append(f"FY{rp.get('fiscal_year')}" + (f" Q{q}" if q else ""))
    return ", ".join(sorted(out)) or "no values"


def repair(db, *, cik: Optional[str] = None, apply: bool = False) -> dict:
    stats: Counter = Counter()
    query: dict[str, Any] = {"aliases": {"$exists": True, "$ne": []}}
    if cik:
        query["cik"] = cik
    for concepts_name, values_name in COLLECTIONS:
        for doc in db[concepts_name].find(query):
            concept = str(doc.get("concept") or "")
            aliases = list(doc.get("aliases") or [])
            merged = [a for a in aliases if are_distinct_net_income(concept, str(a))]
            if not merged:
                continue
            stats["rows_with_merged_alias"] += 1
            print(
                f"  {concepts_name}: {doc.get('cik')} {doc.get('statement_type')} "
                f"{concept} has alias {', '.join(merged)}"
            )
            print(f"      values on this row: {_periods(db, values_name, doc['_id'])}")
            if apply:
                db[concepts_name].update_one(
                    {"_id": doc["_id"]},
                    {"$set": {"aliases": [a for a in aliases if a not in merged]}},
                )
                stats["aliases_removed"] += len(merged)
    return dict(stats)


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument("--cik", default=None, help="limit to one CIK")
    args = parser.parse_args(argv)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]

    print(
        f"{'APPLYING' if args.apply else 'DRY-RUN'} net income alias repair on {db_name}"
    )
    stats = repair(db, cik=args.cik, apply=args.apply)
    print("\nSummary:")
    for key in sorted(stats):
        print(f"  {key:26} {stats[key]}")
    if stats.get("rows_with_merged_alias"):
        print(
            "\nValues on these rows may belong to the other measure: reload those "
            "years with Replace after the alias is removed."
        )
        if not args.apply:
            print("Re-run with --apply to remove the aliases.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
