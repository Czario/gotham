"""Members whose line moved away without them (D-315).

A segment figure of interest income stands under the interest income row. When that row
gets a place in a group ("Other income, net"), a member stored under its old place hangs
under a path no row stands on, and no screen shows whose part it is. Pure: no I/O.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping

from gotham.domain.concepts.canonical import equivalence_class
from gotham.domain.concepts.row_identity import is_polluted_path, parent_path_of

__all__ = ["plan_lost_members"]


def plan_lost_members(rows: Iterable[Mapping[str, Any]]) -> dict[Any, dict[str, str]]:
    """``{row_id: {path}}``: the next free places under the line each one breaks down.

    Only a member without a row above it moves, and only when one row has its line's tag,
    or, where none has, one row has the tag the standard put in its place.
    """
    placed = [r for r in rows if r.get("path") and not is_polluted_path(r["path"])]
    paths = {str(r["path"]) for r in placed}
    lines: dict[str, list[str]] = defaultdict(list)
    for row in placed:
        if not row.get("dimension_concept") and not row.get("abstract"):
            lines[str(row.get("concept"))].append(str(row["path"]))
    # a place without a row still has members that look for theirs: never fill it
    used = {
        ".".join(parts[:depth])
        for parts in (path.split(".") for path in paths)
        for depth in range(1, len(parts) + 1)
    }
    found: dict[Any, dict[str, str]] = {}
    for row in sorted(placed, key=lambda r: str(r["path"])):
        path = str(row["path"])
        above = parent_path_of(path)
        if not row.get("dimension_concept") or not above or above in paths:
            continue
        tag = str(row.get("concept_name"))
        homes = lines.get(tag) or [
            home for name in equivalence_class(tag) for home in lines.get(name, [])
        ]
        if len(homes) != 1:
            continue
        depth = homes[0].count(".") + 1
        taken = [
            int(p.rsplit(".", 1)[1])
            for p in used
            if p.startswith(homes[0] + ".") and p.count(".") == depth
        ]
        new = f"{homes[0]}.{max(taken, default=0) + 1:03d}"
        used.add(new)
        found[row["_id"]] = {"path": new}
        for part in placed:  # what stands under it goes with it
            if str(part["path"]).startswith(path + "."):
                found.setdefault(
                    part["_id"], {"path": new + str(part["path"])[len(path) :]}
                )
    return found
