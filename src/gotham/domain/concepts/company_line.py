"""The lasting identity of a statement line: ``line_id`` (D-236).

A row of ``normalized_concepts_*`` can be deleted and loaded again, and its tag, label
and place change from filing to filing. The line behind it does not: one document per
line in ``company_lines`` keeps the id that charts and settings point at, shared by the
annual and the quarterly row of the line, and it is never deleted.

A line document::

    line_id          opaque, never reused
    cik, statement_type, dimension
    concepts         every tag the line was reported under
    breakdown_of     line_id of the line a breakdown row splits, or the parent of a
                     grouping header; None for a line of the statement
    header, slice    which breakdown of it (grouping header, axis=member pairs)
    hidden           {"annual": bool, "quarterly": bool}
    merged_into      {cadence: {"line_id", "by"}}; ``by`` is "admin" or "load"
    first_period     {cadence: last day of the first period reported}
    metrics          the metrics it is, such as revenue (``domain/metrics``, D-244)

Pure: no I/O.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, NamedTuple, Optional
from uuid import uuid4

from gotham.domain.concepts.line_match import tag_key
from gotham.domain.concepts.row_identity import slice_key

__all__ = ["CADENCES", "LinePlan", "new_line_id", "plan_lines"]

CADENCES = ("annual", "quarterly")


def new_line_id() -> str:
    """A fresh id. It says nothing about the line, because everything else may change."""
    return f"ln_{uuid4().hex}"


class LinePlan(NamedTuple):
    #: row ``_id`` -> fields to set on the row
    rows: dict[Any, dict[str, Any]]
    #: line_id -> the whole line document, only lines that are new or changed
    lines: dict[str, dict[str, Any]]


def _names(row: Mapping[str, Any]) -> list[str]:
    names = [row.get("concept"), *(row.get("aliases") or [])]
    return [str(n) for n in dict.fromkeys(names) if n]


def _is_header(row: Mapping[str, Any]) -> bool:
    return not row.get("dimension_concept") and str(row.get("concept")).startswith(
        "custom:"
    )


def _rank(row: Mapping[str, Any]) -> tuple:
    """A parent before its breakdown: the breakdown's identity needs the parent's."""
    kind = 2 if row.get("dimension_concept") else int(_is_header(row))
    return kind, str(row.get("path") or "~").count("."), str(row.get("_id"))


class _Planner:
    def __init__(
        self,
        rows: Iterable[Mapping[str, Any]],
        lines: Iterable[Mapping[str, Any]],
        cadence: str,
        period_end: Optional[str],
        make_id: Callable[[], str],
    ):
        self.cadence = cadence
        self.period_end = period_end
        self.make_id = make_id
        self.docs = sorted((dict(r) for r in rows), key=_rank)
        self.lines = {str(line["line_id"]): dict(line) for line in lines}
        self.line_of = {r["_id"]: r["line_id"] for r in self.docs if r.get("line_id")}
        self.by_name: dict[str, Any] = {}
        self.by_path: dict[str, dict[str, Any]] = {}
        for row in self.docs:
            if not row.get("dimension_concept"):
                self.by_name.setdefault(str(row.get("concept")), row["_id"])
            path = str(row.get("path") or "")
            if path:
                self.by_path.setdefault(path, row)
        self.taken = set(self.line_of.values())
        #: lines shown by the row they were merged into; no other row may take them
        self.joined = {i for r in self.docs for i in r.get("merged_line_ids") or []}
        self.row_updates: dict[Any, dict[str, Any]] = {}
        self.changed: set[str] = set()

    def _ancestor_line(self, row: Mapping[str, Any]) -> Optional[str]:
        """Walk up ``path`` (then ``parent_concept``) to the owning statement line."""
        path = str(row.get("path") or "")
        while "." in path:
            path = path.rsplit(".", 1)[0]
            ancestor = self.by_path.get(path)
            if (
                ancestor
                and not ancestor.get("dimension_concept")
                and not _is_header(ancestor)
            ):
                lid = self.line_of.get(ancestor["_id"])
                if lid:
                    return lid
        parent_name = row.get("parent_concept")
        if parent_name:
            pid = self.by_name.get(str(parent_name))
            if pid and pid != row.get("_id"):
                return self.line_of.get(pid)
        return None

    def owner(self, row: Mapping[str, Any]) -> Optional[str]:
        """The line this row breaks down, or the line a grouping header stands under."""
        if row.get("dimension_concept"):
            parent = row.get("concept_id") or row.get("parent_concept_id")
            if parent and parent in self.line_of:
                return self.line_of[parent]
            return self._ancestor_line(row)
        if _is_header(row):
            parent = row.get("parent_concept_id") or self.by_name.get(
                str(row.get("parent_concept"))
            )
            if parent and parent in self.line_of:
                return self.line_of[parent]
            return self._ancestor_line(row)
        return None

    def kept_line(self, line_id: str) -> str:
        """The line an admin merged this one into for this cadence, else itself."""
        seen = {line_id}
        while True:
            merge = self.merge_of(line_id)
            target = str(merge.get("line_id") or "")
            if merge.get("by") != "admin" or target in seen or target not in self.lines:
                return line_id
            seen.add(target)
            line_id = target

    def merge_of(self, line_id: str) -> Mapping[str, Any]:
        merges = self.lines[line_id].get("merged_into") or {}
        return merges.get(self.cadence) or {}

    def known_line(self, row: Mapping[str, Any]) -> Optional[str]:
        """The line this row already was, before a reload or in the other cadence."""
        owner = self.owner(row)
        names = {tag_key(n) for n in _names(row)}
        own_slice = slice_key(row.get("dimension_signature"))
        breakdown = bool(row.get("dimension_concept"))
        fits: list[tuple[tuple, str]] = []
        for line_id, line in self.lines.items():
            kept = self.kept_line(line_id)
            if kept in self.taken:
                kept = line_id
            if (
                kept in self.taken
                or kept in self.joined
                or line.get("statement_type") != row.get("statement_type")
                or bool(line.get("dimension")) != breakdown
                or line.get("breakdown_of") != owner
                or (line.get("header") or None) != (row.get("parent_header") or None)
            ):
                continue
            known = {tag_key(n) for n in line.get("concepts") or []}
            same_slice = breakdown and line.get("slice") == own_slice
            if breakdown and own_slice and not same_slice:
                # a renamed member, on one axis only
                if "|" in own_slice or "|" in str(line.get("slice") or ""):
                    continue
            if not same_slice and not names & known:
                continue
            first = (line.get("first_period") or {}).get(self.cadence)
            fits.append(
                (
                    (
                        not same_slice,
                        tag_key(row.get("concept")) not in known,
                        self._apart(first),
                    ),
                    kept,
                )
            )
        if not fits:
            return None
        fits.sort()
        best = {kept for score, kept in fits if score == fits[0][0]}
        return best.pop() if len(best) == 1 else None

    def _apart(self, first: Optional[str]) -> tuple:
        """How far a line's first period is from the one being loaded. Two lines may
        have used one tag in turn; a reload meets them in the same order."""
        if not first or not self.period_end:
            return (1, 0)
        return (0, abs(int(first[:4]) - int(self.period_end[:4])))

    def add(self, row: Mapping[str, Any], line_id: str) -> None:
        self.lines[line_id] = {
            "line_id": line_id,
            "cik": row.get("cik"),
            "statement_type": row.get("statement_type"),
            "dimension": bool(row.get("dimension_concept")),
            "concepts": [],
            "breakdown_of": self.owner(row),
            "header": row.get("parent_header") or None,
            "slice": slice_key(row.get("dimension_signature")) or None,
            "hidden": dict.fromkeys(CADENCES, False),
            "merged_into": dict.fromkeys(CADENCES),
            "first_period": dict.fromkeys(CADENCES),
        }
        self.changed.add(line_id)

    def give_line(self, row: Mapping[str, Any]) -> None:
        line_id = self.known_line(row)
        if line_id is None:
            line_id = self.make_id()
            self.add(row, line_id)
        self.line_of[row["_id"]] = line_id
        self.taken.add(line_id)
        line = self.lines[line_id]
        update: dict[str, Any] = {"line_id": line_id}
        joined = [
            other
            for other in self.lines
            if other != line_id
            and other not in self.taken
            and self.kept_line(other) == line_id
        ]
        if joined:
            # an admin's merge outlives a reload: the tags of both lines find this row
            update["merged_line_ids"] = joined
            self.joined.update(joined)
            tags = [
                t
                for o in (line_id, *joined)
                for t in self.lines[o].get("concepts") or []
            ]
            tags = [*(row.get("aliases") or []), *tags]
            update["aliases"] = [
                t for t in dict.fromkeys(tags) if t != row.get("concept")
            ]
        if (line.get("hidden") or {}).get(self.cadence):
            update["hide"] = True
        self.row_updates[row["_id"]] = update

    def record(self, row: Mapping[str, Any]) -> None:
        """Keep on the line what its row has learnt."""
        line_id = self.line_of[row["_id"]]
        if line_id not in self.lines:  # the row's line document is missing
            self.add(row, line_id)
        line = self.lines[line_id]
        known = list(line.get("concepts") or [])
        # the tags of a merged line stay with that line: the other cadence may still
        # have it as a row of its own
        others = {
            tag
            for gone in row.get("merged_line_ids")
            or self.row_updates.get(row["_id"], {}).get("merged_line_ids")
            or []
            for tag in self.lines.get(gone, {}).get("concepts") or []
        }
        names = [n for n in _names(row) if n not in known and n not in others]
        if names:
            self.change(line_id, concepts=[*known, *names])
        first = line.get("first_period") or {}
        if self.period_end and not first.get(self.cadence):
            self.change(line_id, first_period={**first, self.cadence: self.period_end})
        if self.merge_of(line_id).get("by") == "load":
            self.set_merge(line_id, None)  # it has a row of its own again
        for gone in row.get("merged_line_ids") or []:
            if gone in self.lines and not self.merge_of(gone):
                self.set_merge(gone, {"line_id": line_id, "by": "load"})

    def set_merge(self, line_id: str, merge: Optional[dict[str, str]]) -> None:
        merges = {**(self.lines[line_id].get("merged_into") or {}), self.cadence: merge}
        self.change(line_id, merged_into=merges)

    def change(self, line_id: str, **fields: Any) -> None:
        self.lines[line_id].update(fields)
        self.changed.add(line_id)


def plan_lines(
    rows: Iterable[Mapping[str, Any]],
    lines: Iterable[Mapping[str, Any]],
    cadence: str,
    *,
    period_end: Optional[str] = None,
    make_id: Callable[[], str] = new_line_id,
) -> LinePlan:
    """Give every row without a ``line_id`` its line, and bring the lines up to date.

    ``rows`` and ``lines`` are all of one company's statement type; ``rows`` of one
    cadence. A row that has a ``line_id`` keeps it. ``period_end`` is the last day of
    the period being loaded.
    """
    if cadence not in CADENCES:
        raise ValueError(f"unknown cadence {cadence!r}")
    plan = _Planner(rows, lines, cadence, period_end, make_id)
    for row in plan.docs:
        if not row.get("line_id"):
            plan.give_line(row)
    for row in plan.docs:
        plan.record(row)
    return LinePlan(plan.row_updates, {i: plan.lines[i] for i in plan.changed})
