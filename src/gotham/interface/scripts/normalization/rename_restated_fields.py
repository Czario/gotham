#!/usr/bin/env python3
"""Rename the stored "restated" fields and values to "revised" (D-149).

Documents are copied to ``<collection>_restated_backup`` before they change.
``restatement_type`` becomes ``revision_source``: ``revised_info`` already
holds a different ``revision_type``. Free text (notes, evidence quotes) is
left as written. Running it twice changes nothing the second time.

Dry-run by default; pass ``--apply`` to write.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.rename_restated_fields [--apply]
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from gotham.infrastructure.storage.mongo.client import create_mongo_client

COLLECTIONS = ("concept_values_quarterly", "concept_values_annual")
BACKUP_SUFFIX = "_restated_backup"
KEYS = {
    "is_restated": "is_revised",
    "restated_info": "revised_info",
    "restated_by_accession": "revised_by_accession",
    "restated_by_form": "revised_by_form",
    "restated_filing_date": "revised_filing_date",
    "restatement_type": "revision_source",
    "restated_value": "revised_value",
}
VALUES = {
    "comparative_restatement": "comparative_revision",
    "derived_from_restated": "derived_from_revised",
    # a formal restatement keeps its name (D-151); undo an earlier rename
    "FORMAL_REVISION": "FORMAL_RESTATEMENT",
}
ENUM_FIELDS = ("role", "revision_type", "revision_source")


def renamed(node: Any, field: str = "") -> Any:
    """Return ``node`` with the old field names and enum values replaced."""
    if isinstance(node, dict):
        out: dict[Any, Any] = {}
        for key, value in node.items():
            name = str(KEYS.get(key, key))
            out[name] = renamed(value, name)
        return out
    if isinstance(node, list):
        return [renamed(item, field) for item in node]
    if field in ENUM_FIELDS and isinstance(node, str):
        return VALUES.get(node, node)
    return node


def rename(db: Any, *, apply: bool = False) -> dict[str, int]:
    """Rename in every value collection; returns changed documents per collection."""
    counts: dict[str, int] = {}
    for name in COLLECTIONS:
        collection = db[name]
        backup = db[name + BACKUP_SUFFIX]
        changed = 0
        for doc in collection.find({}):
            new = renamed(doc)
            if new == doc:
                continue
            changed += 1
            if apply:
                # The first copy is the original; never overwrite it.
                backup.update_one(
                    {"_id": doc["_id"]}, {"$setOnInsert": doc}, upsert=True
                )
                collection.replace_one({"_id": doc["_id"]}, new)
        counts[name] = changed
    return counts


def main() -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the changes")
    args = parser.parse_args()
    client = create_mongo_client(os.getenv("MONGODB_URI", "mongodb://localhost:27017/"))
    db = client[os.getenv("DATABASE_NAME", "normalize_data")]
    counts = rename(db, apply=args.apply)
    verb = "renamed" if args.apply else "would rename"
    for name, changed in counts.items():
        print(f"{name}: {verb} {changed} document(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
