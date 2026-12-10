#!/usr/bin/env python3
"""Check a company's stored income statement across all periods (D-185).

Reads the values already stored (annual, quarterly and Q4) and reports what does
not add up: gross profit, operating income and net income arithmetic, quarters
that do not sum to the year, a missing Q4, pretax or net income line, EPS that does
not match net income over shares, a net income line missing from the annual figures.
Writes nothing.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.check_company --cik CIK [--ticker T]

Exit code 1 when anything is blocking, so it can gate a script.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional

from gotham.domain.statements.integrity import BLOCKING, summarize
from gotham.infrastructure.storage.mongo.client import create_mongo_client
from gotham.interface.cli.company_quality import check_company_income


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cik", required=True, help="company CIK (10 digits)")
    args = parser.parse_args(argv)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    cik = args.cik.zfill(10)

    findings = check_company_income(db, cik)
    print(f"Income statement check for {cik} on {db_name}")
    for f in findings:
        print(f"  [{f.severity:8}] {f.period:10} {f.code}: {f.message}")
    counts = summarize(findings)
    print(f"\n{counts[BLOCKING]} blocking, {counts.get('warning', 0)} warning")
    return 1 if counts[BLOCKING] else 0


if __name__ == "__main__":
    sys.exit(main())
