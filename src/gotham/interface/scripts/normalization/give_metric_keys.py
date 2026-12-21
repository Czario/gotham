#!/usr/bin/env python3
"""Give the lines of stored companies their metric keys (D-244).

A load does this for its own company. Run this script after ``domain/metrics`` changed,
or once for companies that were loaded before it existed. It writes only the ``metrics``
field of ``company_lines``: no row, no figure. What an admin set stays. A frozen company
is left alone and listed.

Dry-run by default; pass ``--apply`` to write.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.give_metric_keys \
        [--apply] [--cik CIK] [--report report.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from typing import Any, Optional

from gotham.application.normalization.metric_keys import (
    give_metric_keys,
    plan_company_metrics,
)
from gotham.infrastructure.storage.mongo.client import create_mongo_client
from gotham.infrastructure.storage.mongo.company_lines import (
    COLLECTION,
    MongoCompanyLinesRepo,
)


def run(
    db: Any, *, cik: Optional[str] = None, apply: bool = False
) -> tuple[dict[str, Counter[str]], dict[str, Any], list[str]]:
    """``(counts per metric, details per company, frozen companies)``."""
    repo = MongoCompanyLinesRepo(db)
    frozen = set(db["freeze_states"].distinct("scope.cik"))
    ciks = [cik] if cik else sorted(db[COLLECTION].distinct("cik"))
    counts: dict[str, Counter[str]] = {}
    report: dict[str, Any] = {}
    for company in ciks:
        if company in frozen:
            continue
        plan = (give_metric_keys if apply else plan_company_metrics)(repo, company)
        status: dict[str, str] = {}
        for line in plan.metrics.values():
            for key, record in line.items():
                if status.get(key) != "proven":
                    status[key] = str(record.get("status") or record.get("by"))
        for key in {*status, *plan.review}:
            count = counts.setdefault(key, Counter())
            count[status.get(key, "review only")] += 1
            count["with open periods"] += key in plan.review
        report[company] = {"metrics": plan.metrics, "review": plan.review}
    return counts, report, sorted(frozen & {cik} if cik else frozen)


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument("--cik", default=None, help="limit to one CIK")
    parser.add_argument("--report", default=None, help="write the details to this file")
    args = parser.parse_args(argv)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    print(f"{'APPLYING' if args.apply else 'DRY-RUN'} metric keys on {db_name}")
    counts, report, frozen = run(db, cik=args.cik, apply=args.apply)
    columns = ("proven", "tag", "admin", "review only", "with open periods")
    print(f"  {'metric':36}" + "".join(f"{c:>19}" for c in columns))
    for key in sorted(counts):
        print(f"  {key:36}" + "".join(f"{counts[key][c]:>19}" for c in columns))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as out:
            json.dump(report, out, indent=1)
        print(f"Details: {args.report}")
    if frozen:
        print(f"Frozen, left alone: {', '.join(frozen)}")
    if not args.apply:
        print("Nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
