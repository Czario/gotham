"""Fingerprint of a statement's stored hierarchy (CONC-1b, D-103).

The hierarchy step plans placements against the stored concept rows it read;
persist checks, under the company lock, that those rows are still the same
before it writes the plan. Only placement fields count, so value enrichment
or bookkeeping fields never look like a conflict.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping

#: The fields a hierarchy plan depends on.
PLACEMENT_FIELDS: tuple[str, ...] = (
    "_id",
    "concept",
    "path",
    "order_key",
    "parent_concept",
    "dimension_concept",
    "parent_header",
    "aliases",
)


def statement_key(form_type: Any, statement_type: Any) -> str:
    """The key one statement's fingerprint is recorded under (one company)."""
    return f"{form_type}|{statement_type}"


def _placement(row: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for field in PLACEMENT_FIELDS:
        value = row.get(field)
        if field == "aliases" and isinstance(value, (list, tuple, set)):
            value = sorted(str(v) for v in value)
        out.append(json.dumps(value, sort_keys=True, default=str))
    return out


def fingerprint_rows(rows: Iterable[Mapping[str, Any]]) -> str:
    """A digest of the rows' placement, independent of row order."""
    canonical = sorted(_placement(r) for r in rows)
    payload = json.dumps(canonical, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
