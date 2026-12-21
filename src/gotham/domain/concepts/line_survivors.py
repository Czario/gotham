"""Cycle-safe resolution of merged ``company_lines`` ids.

Every absorbed line in ``company_lines`` points at its target via a single
cadence-independent field::

    merged_into: {"line_id": "<survivor>", "by": "admin" | "load", "at": datetime} | None

Rows in ``normalized_concepts_annual`` and ``normalized_concepts_quarterly``
always carry the surviving ``line_id`` and never carry ``merged_line_ids``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Optional

__all__ = [
    "absorbed_ids",
    "build_survivor_map",
    "load_survivor_map",
    "survivor",
]


def build_survivor_map(docs: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Map every absorbed ``line_id`` to its final surviving ``line_id``.

    Cycle-safe: lines participating in or leading into a cycle are omitted.
    Missing targets (a ``merged_into.line_id`` not present in ``docs``) are
    not followed; a chain stops at the last known ``line_id``.
    Legacy per-cadence ``merged_into`` shapes without a top-level ``line_id``
    are gracefully ignored.
    """
    known: set[str] = set()
    direct: dict[str, str] = {}
    for doc in docs:
        lid = doc.get("line_id")
        if not lid:
            continue
        lid_str = str(lid)
        known.add(lid_str)
        mi = doc.get("merged_into")
        if isinstance(mi, Mapping):
            target = mi.get("line_id")
            if target and str(target) != lid_str:
                direct[lid_str] = str(target)

    resolved: dict[str, str] = {}
    for start in direct:
        cur = start
        seen = {cur}
        cycled = False
        while cur in direct:
            nxt = direct[cur]
            if nxt not in known:
                break
            if nxt in seen:
                cycled = True
                break
            seen.add(nxt)
            cur = nxt
        if not cycled and cur != start:
            resolved[start] = cur
    return resolved


def load_survivor_map(db: Any, cik: Optional[str]) -> dict[str, str]:
    """Read ``company_lines`` for ``cik`` and return :func:`build_survivor_map`."""
    if db is None or not cik:
        return {}
    try:
        docs = db["company_lines"].find({"cik": cik}, {"line_id": 1, "merged_into": 1})
        return build_survivor_map(docs)
    except Exception:
        return {}


def survivor(survivor_map: Mapping[str, str], line_id: str) -> str:
    """Return the final surviving ``line_id`` for ``line_id`` (or ``line_id`` itself)."""
    cur = line_id
    seen = {cur}
    while cur in survivor_map:
        nxt = survivor_map[cur]
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cur = nxt
    return cur


def absorbed_ids(survivor_map: Mapping[str, str], line_id: str) -> list[str]:
    """Return all ``line_id``s (including ``line_id`` itself) whose survivor is ``line_id``."""
    return [
        line_id,
        *sorted(
            lid
            for lid, target in survivor_map.items()
            if target == line_id and lid != line_id
        ),
    ]
