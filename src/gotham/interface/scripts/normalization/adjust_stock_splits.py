#!/usr/bin/env python3
"""Put the share figures of stored companies on the share basis of today (D-344).

A load does this for its own company. Run this script after the price service, which
finds new splits, and once for companies that were loaded before it existed. It writes
only ``split_adjusted`` of share and per-share values and ``stock_splits`` of the company:
no filed figure changes. A frozen company is left alone and listed.

Dry-run by default; pass ``--apply`` to write.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.adjust_stock_splits \
        [--apply] [--cik CIK ...] [--show] [--report report.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import asdict
from typing import Any, Optional

from gotham.application.normalization.stock_splits import (
    SplitPlan,
    adjust_company_for_splits,
    plan_company_splits,
)
from gotham.domain.statements.stock_splits import COLLECTION
from gotham.infrastructure.storage.mongo.client import create_mongo_client
from gotham.infrastructure.storage.mongo.stock_splits import MongoStockSplitsRepo


def run(
    db: Any, *, ciks: Optional[list[str]] = None, apply: bool = False
) -> tuple[Counter[str], dict[str, SplitPlan], list[str]]:
    """``(totals, plan per company, frozen companies)``."""
    repo = MongoStockSplitsRepo(db)
    frozen = set(db["freeze_states"].distinct("scope.cik"))
    wanted = ciks or sorted(c for c in db[COLLECTION].distinct("cik") if c)
    totals: Counter[str] = Counter()
    plans: dict[str, SplitPlan] = {}
    for cik in wanted:
        if cik in frozen:
            continue
        plan = (adjust_company_for_splits if apply else plan_company_splits)(repo, cik)
        plans[cik] = plan
        totals.update(plan.counts())
        totals["companies"] += 1
    return totals, plans, sorted(frozen & set(wanted))


def _show(cik: str, plan: SplitPlan) -> None:
    print(f"\n{cik}: " + ", ".join(f"{s.label} on {s.date}" for s in plan.splits))
    rows: dict[tuple[str, str, str], list[str]] = {}
    for f in sorted(plan.figures, key=lambda f: (f.year, f.quarter)):
        period = f"{f.year}-Q{f.quarter}" if f.quarter else str(f.year)
        cell = f"{period}: {f.value:g}"
        if f.record and f.record["status"] == "adjusted":
            cell += f" -> {f.record['value']:g} (x{f.record['factor']:g})"
        elif f.record and f.record["status"] == "review":
            cell += " REVIEW"
        name = f"{f.tag} [{f.label}]" if f.part else f.tag
        rows.setdefault((f.cadence, name, ""), []).append(cell)
    for (cadence, name, _), cells in sorted(rows.items()):
        print(f"  {cadence} {name}\n    " + "; ".join(cells))


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument("--cik", nargs="+", default=None, help="limit to these CIKs")
    parser.add_argument("--show", action="store_true", help="print every figure")
    parser.add_argument("--report", default=None, help="write the details to this file")
    args = parser.parse_args(argv)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    print(f"{'APPLYING' if args.apply else 'DRY-RUN'} stock splits on {db_name}")
    totals, plans, frozen = run(db, ciks=args.cik, apply=args.apply)
    if args.show:
        for cik, plan in plans.items():
            _show(cik, plan)
    for key in (
        "companies",
        "splits",
        "not_seen",
        "adjusted",
        "not_needed",
        "review",
        "changed",
    ):
        print(f"  {key:12}{totals[key]:>8}")
    if args.report:
        details = {
            cik: [asdict(f) | {"value_id": str(f.value_id)} for f in plan.figures]
            for cik, plan in plans.items()
        }
        with open(args.report, "w", encoding="utf-8") as out:
            json.dump(details, out, indent=1)
        print(f"Details: {args.report}")
    if frozen:
        print(f"Frozen, left alone: {', '.join(frozen)}")
    if not args.apply:
        print("Nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
