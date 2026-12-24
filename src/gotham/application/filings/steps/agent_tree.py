"""What may be taken from the tree of a hierarchy agent. Pure: no I/O.

``only_adds`` (D-259): may the tree of an agent that never called finalize be used?
A half-applied tree splits the stored one, so it was always thrown away (D-174). But an
agent also runs out of steps with every new line in its place, polishing a grouping
header; then the new lines got a default place at the end of the statement. Its tree is
used when it only adds to the stored one.

``new_plan_rows`` (D-262): the tree holds every stored row, the filing only its own.
"""

from __future__ import annotations

from typing import Any, Container, Iterable, Mapping, Optional

__all__ = ["new_plan_rows", "only_adds"]


def _places(tree: Mapping[str, Any]) -> dict[tuple[str, str, str], tuple[str, str]]:
    places = {}
    for kind, parent in (("rows", "parent"), ("dims", "parent_concept")):
        for item in tree.get(kind) or []:
            key = (kind, str(item.get("concept")), str(item.get(parent) or ""))
            places[key] = (
                str(item.get("path") or ""),
                str(item.get("order_key") or ""),
            )
    return places


def only_adds(
    preview: Optional[Mapping[str, Any]],
    stored: Mapping[str, Any],
    renames: Mapping[str, str],
) -> bool:
    """True when every stored line keeps its place and every added one has its own.

    ``renames``: stored tags that a merge replaced by the filing's tag.
    """
    if not preview or not preview.get("rows"):
        return False
    new, before = _places(preview), _places(stored)
    kept = {
        (kind, renames.get(concept, concept), renames.get(parent, parent)): place
        for (kind, concept, parent), place in before.items()
    }
    if any(new.get(key) != place for key, place in kept.items()):
        return False
    added = [place for key, place in new.items() if key not in kept]
    taken = {path for path, _ in kept.values()}
    paths = [path for path, _ in added]
    return all(paths) and len(set(paths)) == len(paths) and not taken & set(paths)


def new_plan_rows(
    rows: Iterable[Mapping[str, Any]],
    stored: Container[str],
    members: Iterable[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """The rows of the tree to write with a filing besides the lines it reports.

    A stored line the filing does not report has nothing to write. Written anyway, a
    line the filing gives a new tag came back under its old one as an empty row. The
    line a breakdown of the filing belongs to is kept: its members hang on it.
    """
    parents = {
        str(m.get(name))
        for m in members
        for name in ("parent_concept", "container_concept")
        if m.get(name)
    }
    return [
        r
        for r in rows
        if (concept := str(r.get("concept") or "")).startswith("custom:")
        or concept not in stored
        or concept in parents
    ]
