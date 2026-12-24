"""Fingerprint of a statement's stored hierarchy (CONC-1b, D-103).

The hierarchy step plans placements against the stored concept rows it read;
persist checks, under the company lock, that those rows are still the same
before it writes the plan. Only placement fields count, so value enrichment
or bookkeeping fields never look like a conflict. The computed ``system:`` rows
(margins, free cash flow) are left out: the ratio engine writes them at any time and
no plan places a line of the filing by them (D-253).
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


def _is_planned(row: Mapping[str, Any]) -> bool:
    return not str(row.get("concept") or "").startswith("system:")


def fingerprint_rows(rows: Iterable[Mapping[str, Any]]) -> str:
    """A digest of the rows' placement, independent of row order."""
    canonical = sorted(_placement(r) for r in rows if _is_planned(r))
    payload = json.dumps(canonical, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def placement_snapshot(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """Each row's placement fields by ``_id``, kept to say later what changed."""
    snap: dict[str, dict[str, str]] = {}
    for row in filter(_is_planned, rows):
        key = str(row.get("_id"))
        snap[key] = dict(zip(PLACEMENT_FIELDS, _placement(row), strict=True))
    return snap


def describe_changes(
    before: Mapping[str, Mapping[str, str]],
    rows: Iterable[Mapping[str, Any]],
    *,
    limit: int = 12,
) -> list[str]:
    """Plain lines naming the rows that were added, removed or moved.

    ``before`` is a :func:`placement_snapshot`; ``rows`` the stored rows now.
    At most ``limit`` lines, then a "... and N more" line.
    """
    now = placement_snapshot(rows)
    by_id = {str(r.get("_id")): r for r in rows}
    lines: list[str] = []
    for key in sorted(now.keys() - before.keys()):
        lines.append(
            f"added {by_id[key].get('concept')} (path {by_id[key].get('path')})"
        )
    for key in sorted(before.keys() - now.keys()):
        old = before[key]
        lines.append(
            f"removed {json.loads(old['concept'])} (path {json.loads(old['path'])})"
        )
    for key in sorted(now.keys() & before.keys()):
        if now[key] == before[key]:
            continue
        fields = [
            f for f in PLACEMENT_FIELDS if f != "_id" and now[key][f] != before[key][f]
        ]
        detail = ", ".join(f"{f} {before[key][f]} -> {now[key][f]}" for f in fields)
        lines.append(f"changed {by_id[key].get('concept')}: {detail}")
    if len(lines) > limit:
        lines = lines[:limit] + [f"... and {len(lines) - limit} more"]
    return lines
