"""One ``path`` per row of a statement (D-240).

A path says where a row stands: ``001.003`` is the third child of ``001``. When two rows
share it, nobody can tell whose child ``001.003.001`` is. Rows that share a path are
moved apart here in the order the screen shows them (path, then order key), so nothing
changes place; a child goes with the parent that owns it.

``404`` / ``555`` hold rows without a place and stay shared. ``100`` belongs to the
performance metrics of the ratio engine.

Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

from gotham.domain.concepts.row_identity import (
    POLLUTED_PATH_SEGMENTS,
    is_polluted_path,
)

__all__ = ["plan_unique_paths"]

_PATH = re.compile(r"\d+(\.\d+)*")
_PERFORMANCE_METRICS = "100"
_RESERVED = {int(s) for s in (*POLLUTED_PATH_SEGMENTS, _PERFORMANCE_METRICS)}


class _Node:
    """A row, or a path segment above a row that no row stands on."""

    def __init__(self, number: int, text: str, row: Optional[Mapping[str, Any]] = None):
        self.number = number
        self.text = text
        self.row = row
        self.above: Optional[_Node] = None
        self.children: list[_Node] = []

    def add(self, child: _Node) -> None:
        child.above = self
        self.children.append(child)

    def line_up(self) -> list[Mapping[str, Any]]:
        """This row and the rows above it."""
        node: Optional[_Node] = self
        rows = []
        while node is not None:
            if node.row is not None:
                rows.append(node.row)
            node = node.above
        return rows

    def on_screen(self) -> tuple:
        row = self.row or {}
        return self.number, str(row.get("order_key") or "z"), str(row.get("concept"))


def _is_performance_metric(row: Mapping[str, Any]) -> bool:
    return str(row["path"]).split(".")[0] == _PERFORMANCE_METRICS and str(
        row.get("concept")
    ).startswith("system:")


def _owner(row: Mapping[str, Any], parents: list[_Node]) -> _Node:
    """Which of the rows on one path ``row`` belongs to."""
    if len(parents) == 1:
        return parents[0]
    # a breakdown may name the row above its grouping header, so look further up too
    for link in (row.get("parent_concept_id"), row.get("concept_id")):
        linked = [p for p in parents if link in [r.get("_id") for r in p.line_up()]]
        if link is not None and len(linked) == 1:
            return linked[0]
    name = row.get("parent_concept")
    named = [
        p
        for p in parents
        if name
        and any(
            name in (r.get("concept"), *(r.get("aliases") or [])) for r in p.line_up()
        )
    ]
    if len(named) == 1:
        return named[0]
    # nothing says whose child it is: the screen shows it under the first one
    return min(parents, key=_Node.on_screen)


def _tree(rows: Iterable[Mapping[str, Any]]) -> _Node:
    root = _Node(0, "")
    at: dict[str, list[_Node]] = {"": [root]}

    def parents_at(path: str, row: Mapping[str, Any]) -> _Node:
        if path not in at:
            above, _, text = path.rpartition(".")
            gap = _Node(int(text), text)
            parents_at(above, row).add(gap)
            at[path] = [gap]
        return _owner(row, at[path])

    placed = [
        row
        for row in rows
        if _PATH.fullmatch(str(row.get("path") or ""))
        and not is_polluted_path(row["path"])
        and not _is_performance_metric(row)
    ]
    for row in sorted(placed, key=lambda r: str(r["path"]).count(".")):
        path = str(row["path"])
        above, _, text = path.rpartition(".")
        node = _Node(int(text), text, row)
        parents_at(above, row).add(node)
        at.setdefault(path, []).append(node)
    return root


def _number(node: _Node, path: str, updates: dict[Any, dict[str, str]]) -> None:
    taken = {c.number for c in node.children if c.row is None} | _RESERVED
    last = -1
    for child in sorted(node.children, key=_Node.on_screen):
        if child.row is None:
            text = child.text
        else:
            number = max(child.number, last + 1)
            while number in taken:
                number += 1
            last = number
            text = child.text if number == child.number else f"{number:03d}"
        own = f"{path}.{text}" if path else text
        if child.row is not None and own != child.row["path"]:
            updates[child.row["_id"]] = {"path": own, "parent_path": path}
        _number(child, own, updates)


def plan_unique_paths(rows: Iterable[Mapping[str, Any]]) -> dict[Any, dict[str, str]]:
    """``{row_id: {path, parent_path}}`` for the rows of one statement that must move."""
    updates: dict[Any, dict[str, str]] = {}
    _number(_tree(rows), "", updates)
    return updates
