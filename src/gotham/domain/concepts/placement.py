"""Default ``path`` and ``order_key`` for a concept the agent did not place (D-148).

No concept is inserted without both. A default is a free slot: after the last
child of its parent when the parent is placed, else after the last root. It is
never a ``404``/``555`` path, whose rows get no values.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

from gotham.domain.concepts.row_identity import (
    POLLUTED_PATH_SEGMENTS,
    is_polluted_path,
    parent_path_of,
)

_PATH = re.compile(r"\d+(\.\d+)*")
_ORDER_KEY = re.compile(r"[0-9a-z]+")


def has_placement(path: Any, order_key: Any) -> bool:
    """True when both are present and well formed."""
    return bool(
        _PATH.fullmatch(str(path or "")) and _ORDER_KEY.fullmatch(str(order_key or ""))
    )


def _rank(order_key: Any) -> int:
    rank = 0
    for char in str(order_key or ""):
        if not "a" <= char <= "z":
            return 0
        rank = rank * 26 + ord(char) - ord("a") + 1
    return rank


def _key(rank: int) -> str:
    chars = ""
    while rank > 0:
        rank, rest = divmod(rank - 1, 26)
        chars = chr(ord("a") + rest) + chars
    return chars


def default_placement(
    rows: Iterable[Mapping[str, Any]], parent_path: Optional[str] = None
) -> tuple[str, str]:
    """A free ``(path, order_key)`` among ``rows`` of the same company statement."""
    if not _PATH.fullmatch(str(parent_path or "")) or is_polluted_path(parent_path):
        parent_path = None
    prefix = f"{parent_path}." if parent_path else ""
    last_number, last_rank = 0, 0
    for row in rows:
        path = str(row.get("path") or "")
        if not path.startswith(prefix) or not path[len(prefix) :].isdigit():
            continue
        segment = path[len(prefix) :]
        if segment in POLLUTED_PATH_SEGMENTS:
            continue
        last_number = max(last_number, int(segment))
        last_rank = max(last_rank, _rank(row.get("order_key")))
    number = last_number + 1
    while f"{number:03d}" in POLLUTED_PATH_SEGMENTS:
        number += 1
    return f"{prefix}{number:03d}", _key(last_rank + 1)


def place(
    doc: dict,
    rows: Iterable[Mapping[str, Any]],
    *,
    parent_concept: Optional[str] = None,
    parent_path: Optional[str] = None,
    parent_concept_id: Any = None,
) -> dict:
    """Give ``doc`` a default placement, under its parent when that is placed."""
    rows = list(rows)
    p_concept = (
        parent_concept if parent_concept is not None else doc.get("parent_concept")
    )
    p_path = parent_path if parent_path is not None else doc.get("parent_path")
    parent_id = (
        parent_concept_id
        if parent_concept_id is not None
        else doc.get("parent_concept_id")
    )
    parent = (
        next((r for r in rows if r.get("_id") == parent_id), None)
        if parent_id is not None
        else None
    ) or next(
        (
            r
            for r in rows
            if p_concept
            and r.get("concept") == p_concept
            and not r.get("dimension_concept")
        ),
        None,
    )
    resolved_parent_path = (
        parent.get("path") if parent else (p_path or parent_path_of(doc.get("path")))
    )
    doc["path"], doc["order_key"] = default_placement(rows, resolved_parent_path)
    doc["default_placement"] = True
    return doc
