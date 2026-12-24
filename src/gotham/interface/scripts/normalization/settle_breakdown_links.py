#!/usr/bin/env python3
"""Put right the breakdown links of stored companies that name the wrong total (D-345).

A load does this for its own company. Run this script once for companies that were loaded
before. It writes only ``company_lines.breakdown_of``, and the report keeps the link as it
was. A frozen company is left alone and listed.

Dry-run by default; pass ``--apply`` to write.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.settle_breakdown_links \
        [--apply] [--cik CIK ...] [--report report.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Optional

from gotham.application.normalization.filing_lines import (
    plan_links_of_company,
    settle_breakdown_links,
)
from gotham.infrastructure.storage.mongo.client import create_mongo_client
from gotham.infrastructure.storage.mongo.company_lines import (
    COLLECTION,
    MongoCompanyLinesRepo,
)


def run(
    db: Any, *, ciks: Optional[list[str]] = None, apply: bool = False
) -> tuple[dict[str, dict], list[str]]:
    """``(corrected links per company, frozen companies)``. One company at a time."""
    repo = MongoCompanyLinesRepo(db)
    frozen = set(db["freeze_states"].distinct("scope.cik"))
    wanted = ciks or sorted(c for c in db[COLLECTION].distinct("cik") if c)
    links: dict[str, dict] = {}
    for cik in wanted:
        if cik in frozen:
            continue
        plan = (settle_breakdown_links if apply else plan_links_of_company)(repo, cik)
        if plan:
            links[cik] = plan
    return links, sorted(frozen & set(wanted))


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument("--cik", nargs="+", default=None, help="limit to these CIKs")
    parser.add_argument("--report", default=None, help="write the details to this file")
    args = parser.parse_args(argv)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    print(f"{'APPLYING' if args.apply else 'DRY-RUN'} breakdown links on {db_name}")
    links, frozen = run(db, ciks=args.cik, apply=args.apply)
    for cik, plan in links.items():
        print(f"  {cik}: {len(plan)}")
    print(f"  lines with a wrong link: {sum(map(len, links.values()))}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as out:
            json.dump(links, out, indent=1)
        print(f"Details: {args.report}")
    if frozen:
        print(f"Frozen, left alone: {', '.join(frozen)}")
    if not args.apply:
        print("Nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
