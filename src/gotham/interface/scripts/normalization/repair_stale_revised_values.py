#!/usr/bin/env python3
"""Move a revised cell's stored value to its newest revision (D-183).

A cell with ``is_revised`` keeps its filing lineage in ``revisions`` and its
current number in ``value``. The load keeps the two in step, but a cell can end
up with ``value`` still at an older revision (a manual edit, a revert that kept
the revisions, a load from before the current logic). The admin dialog then
showed the original as both "As Originally Reported" and "Latest Revised".

For each such cell this sets ``value`` to the newest non-preliminary revision
(the row the lineage marks as latest) and refreshes the delta in
``revised_info``. ``as_reported`` and ``revisions`` are not touched.

Dry-run by default (lists every cell); pass ``--apply`` to write.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.repair_stale_revised_values [--apply] [--cik CIK]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from typing import Any, Dict, Optional

from gotham.application.normalization.revisions.revision_tracker import (
    is_within_rounding_tolerance,
)
from gotham.infrastructure.storage.mongo.client import create_mongo_client

COLLECTIONS = ("concept_values_annual", "concept_values_quarterly")


def newest_revision(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The revision the lineage marks latest: last non-preliminary, else last."""
    revisions = [r for r in (doc.get("revisions") or []) if isinstance(r, dict)]
    revisions = [r for r in revisions if isinstance(r.get("value"), (int, float))]
    if not revisions:
        return None
    formal = [r for r in revisions if r.get("role") != "preliminary_earnings"]
    return (formal or revisions)[-1]


def _refreshed_revised_info(doc: Dict[str, Any], newest: Dict[str, Any]) -> dict:
    info = dict(doc.get("revised_info") or {})
    as_reported = doc.get("as_reported") or {}
    original = as_reported.get("value")
    if isinstance(original, (int, float)):
        delta = float(newest["value"]) - float(original)
        info["previous_value"] = float(original)
        info["delta"] = delta
        info["delta_pct"] = round(delta / abs(original), 6) if original else None
    info["revised_by_accession"] = newest.get("accession_number")
    info["revised_by_form"] = newest.get("form_type")
    info["revised_filing_date"] = newest.get("filing_date")
    return info


def repair(db, *, cik: Optional[str] = None, apply: bool = False) -> dict:
    stats: Counter = Counter()
    for name in COLLECTIONS:
        query: Dict[str, Any] = {"is_revised": True, "revisions.0": {"$exists": True}}
        if cik:
            query["cik"] = cik
        for doc in db[name].find(query):
            stats["revised_cells_checked"] += 1
            newest = newest_revision(doc)
            stored = doc.get("value")
            if newest is None or not isinstance(stored, (int, float)):
                continue
            if is_within_rounding_tolerance(
                stored, newest["value"], None, newest.get("decimals")
            ):
                continue
            stats["stale_cells"] += 1
            print(
                f"  {name}: {doc.get('cik')} {doc.get('statement_type')} "
                f"{doc.get('period_date') or doc.get('fiscal_year')} "
                f"value {stored:,.0f} -> {newest['value']:,.0f} "
                f"({newest.get('form_type')} {newest.get('accession_number')})"
            )
            if apply:
                db[name].update_one(
                    {"_id": doc["_id"]},
                    {
                        "$set": {
                            "value": float(newest["value"]),
                            "revised_info": _refreshed_revised_info(doc, newest),
                        }
                    },
                )
                stats["cells_fixed"] += 1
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
        f"{'APPLYING' if args.apply else 'DRY-RUN'} stale revised values on {db_name}"
    )
    stats = repair(db, cik=args.cik, apply=args.apply)
    print("\nSummary:")
    for key in sorted(stats):
        print(f"  {key:24} {stats[key]}")
    if not args.apply and stats.get("stale_cells"):
        print("\nRe-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
