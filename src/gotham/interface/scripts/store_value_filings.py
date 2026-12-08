#!/usr/bin/env python3
"""Store the filing behind every stored value, for audit (D-156).

For each company with values, every accession its values cite (value,
as-reported and revision history) gets its filing stored compressed under
``SEC_HTML_DOWNLOAD_PATH``. Filings already stored are skipped, so it can be
re-run. Without ``--apply`` it only counts what is missing.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.store_value_filings [--ticker T ...] [--apply]
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from gotham.infrastructure.documents import mda
from gotham.infrastructure.documents.value_filings import (
    VALUE_COLLECTIONS,
    ensure_value_filings,
    is_stored,
    value_accessions,
)
from gotham.infrastructure.storage.mongo.client import create_mongo_client


def value_ciks(db: Any) -> list[str]:
    ciks: set[str] = set()
    for name in VALUE_COLLECTIONS:
        for cik in db[name].distinct("cik"):
            digits = "".join(ch for ch in str(cik or "") if ch.isdigit())
            if digits:
                ciks.add(digits.zfill(10))
    return sorted(ciks)


def run(db: Any, sec_client: Any, ciks: list[str], *, apply: bool) -> dict[str, int]:
    totals = {
        "companies": 0,
        "checked": 0,
        "already_stored": 0,
        "stored": 0,
        "missing": 0,
    }
    base = mda.resolve_html_dir(None)
    for cik in ciks:
        ticker = sec_client.get_ticker_from_cik(cik) or f"CIK_{cik.lstrip('0')}"
        totals["companies"] += 1
        if apply:
            res = ensure_value_filings(db, sec_client, cik, ticker)
            missing = len(res["missing"])
            print(f"{ticker}: {res['stored']} stored, {missing} could not be stored")
        else:
            accs = value_accessions(db, cik)
            done = sum(1 for a in accs if is_stored(ticker, a, base))
            res = {"checked": len(accs), "already_stored": done, "stored": 0}
            missing = len(accs) - done
            if missing:
                print(f"{ticker}: {missing} of {len(accs)} cited filing(s) missing")
        totals["checked"] += res["checked"]
        totals["already_stored"] += res["already_stored"]
        totals["stored"] += res["stored"]
        totals["missing"] += missing
    return totals


def main(argv: list[str] | None = None) -> int:
    from gotham.interface.composition import install_runtime
    from gotham.infrastructure.sec.submissions import SECAPIClient

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ticker", action="append", default=[], help="limit to a ticker"
    )
    parser.add_argument("--apply", action="store_true", help="download what is missing")
    args = parser.parse_args(argv)
    client = create_mongo_client(os.getenv("MONGODB_URI", "mongodb://localhost:27017/"))
    db = client[os.getenv("DATABASE_NAME", "normalize_data")]
    sec = SECAPIClient(database=db)
    if args.ticker:
        from gotham.infrastructure.sec.ticker_resolver import get_ticker_to_cik

        mapping = {k.upper(): v for k, v in get_ticker_to_cik().items()}
        ciks = [
            str(mapping[t.upper()]).zfill(10)
            for t in args.ticker
            if t.upper() in mapping
        ]
    else:
        ciks = value_ciks(db)
    totals = run(db, sec, ciks, apply=args.apply)
    print(" ".join(f"{k}={v}" for k, v in totals.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
