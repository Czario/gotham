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
    merged_into      {"line_id": str, "by": "admin" | "load", "at": datetime} | None
    first_period     {cadence: last day of the first period reported}
    metrics          the metrics it is, such as revenue (``domain/metrics``, D-244)

Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Optional
from uuid import uuid4

from gotham.domain.concepts.canonical import are_distinct_net_income, equivalence_class
from gotham.domain.concepts.line_match import are_incompatible_concepts, tag_key
from gotham.domain.concepts.line_survivors import build_survivor_map, survivor
from gotham.domain.concepts.row_identity import (
    is_polluted_path,
    owner_row_of,
    slice_key,
)

__all__ = [
    "CADENCES",
    "LinePlan",
    "new_line_id",
    "plan_lines",
    "reconcile_cadence_lines",
]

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


def _header_slot(header: Any, breakdown: bool, slice_val: Any) -> Optional[str]:
    """Ignore synthetic ``custom:`` grouping header spelling differences when a
    dimensional breakdown has an explicit ``slice`` under the same parent line."""
    hdr = str(header) if header else None
    if breakdown and slice_val and hdr and hdr.startswith("custom:"):
        return None
    return hdr


def _rank(row: Mapping[str, Any]) -> tuple:
    """A parent before its breakdown: the breakdown's identity needs the parent's. A
    member on the statement chooses its line before one that is parked."""
    kind = 2 if row.get("dimension_concept") else int(_is_header(row))
    parked = kind == 2 and is_polluted_path(row.get("path"))
    depth = str(row.get("path") or "~").count(".")
    return kind, parked, depth, str(row.get("_id"))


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
        #: tag -> the row on the statement that has it; None when several do
        self.by_name: dict[str, Any] = {}
        self.by_path: dict[str, dict[str, Any]] = {}
        for row in self.docs:
            if not row.get("dimension_concept"):
                name = str(row.get("concept"))
                self.by_name[name] = None if name in self.by_name else row["_id"]
            path = str(row.get("path") or "")
            if path and not is_polluted_path(path):
                self.by_path.setdefault(path, row)
        self.taken = set(self.line_of.values())
        self.survivor_map = build_survivor_map(self.lines.values())
        #: lines absorbed into another line; no row may take an absorbed id
        self.joined = set(self.survivor_map.keys())
        self._unplaced: Optional[Counter[str]] = None
        self._unlinked: Counter[str] = Counter()
        self.row_updates: dict[Any, dict[str, Any]] = {}
        self.changed: set[str] = set()

    def _ancestor_line(self, row: Mapping[str, Any]) -> Optional[str]:
        """Walk up ``path`` to the owning statement line."""
        ancestor = owner_row_of(row, self.by_path)
        if ancestor is not None and not _is_header(ancestor):
            lid = self.line_of.get(ancestor["_id"])
            if lid:
                return lid
        return None

    def owner(self, row: Mapping[str, Any]) -> Optional[str]:
        """The line this row breaks down, or the line a grouping header stands under.

        A member without a place on the statement (``404``, ``555``, or no row above it)
        breaks down the line whose tag it was filed under (D-345).
        """
        breakdown = bool(row.get("dimension_concept"))
        if not breakdown and not _is_header(row):
            return None
        line_id = self._ancestor_line(row)
        if line_id is None and breakdown:
            line_id = self.line_of.get(self.by_name.get(str(row.get("concept_name"))))
        return line_id

    def kept_line(self, line_id: str) -> str:
        """The surviving line this one was merged into, else itself."""
        return survivor(self.survivor_map, line_id)

    def merge_of(self, line_id: str) -> Mapping[str, Any]:
        merge = self.lines[line_id].get("merged_into")
        return merge if isinstance(merge, Mapping) and merge.get("line_id") else {}

    def known_line(self, row: Mapping[str, Any]) -> Optional[str]:
        """The line this row already was, before a reload or in the other cadence."""
        owner = self.owner(row)
        raw_names = _names(row)
        names = {tag_key(n) for n in raw_names}
        own_slice = slice_key(row.get("dimension_signature"))
        breakdown = bool(row.get("dimension_concept"))
        # a member without a place may have a line that was never told its total
        may_be_unlinked = breakdown and self._only_unlinked(row)
        equiv_names = (
            set()
            if breakdown
            else {tag_key(eq) for n in raw_names for eq in equivalence_class(n)} - names
        )
        fits: list[tuple[tuple, str]] = []
        for line_id, line in self.lines.items():
            kept = self.kept_line(line_id)
            link = line.get("breakdown_of")
            link = self.kept_line(link) if link else None
            if (
                kept in self.taken
                or kept in self.joined
                or line.get("statement_type") != row.get("statement_type")
                or bool(line.get("dimension")) != breakdown
                or (link != owner and not (may_be_unlinked and link is None))
                or _header_slot(line.get("header"), breakdown, line.get("slice"))
                != _header_slot(row.get("parent_header"), breakdown, own_slice)
            ):
                continue
            line_concepts = list(line.get("concepts") or [])
            known = {tag_key(n) for n in line_concepts}
            same_slice = breakdown and line.get("slice") == own_slice
            if breakdown and own_slice and not same_slice:
                # a renamed member, on one axis only
                if "|" in own_slice or "|" in str(line.get("slice") or ""):
                    continue
            exact_name = bool(names & known)
            equiv_name = (
                not exact_name
                and not breakdown
                and bool(equiv_names & known)
                and not any(
                    are_distinct_net_income(str(row.get("concept") or ""), str(c))
                    or are_incompatible_concepts(str(row.get("concept") or ""), str(c))
                    for c in line_concepts
                )
            )
            if not same_slice and not exact_name and not equiv_name:
                continue
            first = (line.get("first_period") or {}).get(self.cadence)
            fits.append(
                (
                    (
                        (line.get("slice") or "") != own_slice,
                        link != owner,
                        not exact_name,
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

    def _only_unlinked(self, row: Mapping[str, Any]) -> bool:
        """This row, without a place, and one line without a total have this member; with
        more of either, nothing says which belong together."""
        if self._ancestor_line(row) is not None:
            return False
        tag = tag_key(row.get("concept"))
        if self._unplaced is None:
            self._unplaced = Counter(
                tag_key(r.get("concept"))
                for r in self.docs
                if r.get("dimension_concept") and self._ancestor_line(r) is None
            )
            self._unlinked = Counter(
                name
                for line in self.lines.values()
                if line.get("dimension") and not line.get("breakdown_of")
                for name in {tag_key(c) for c in line.get("concepts") or []}
            )
        return self._unplaced[tag] == 1 and self._unlinked[tag] == 1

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
            "merged_into": None,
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
        names = [n for n in _names(row) if n not in known]
        if names:
            self.change(line_id, concepts=[*known, *names])
        first = line.get("first_period") or {}
        if self.period_end and not first.get(self.cadence):
            self.change(line_id, first_period={**first, self.cadence: self.period_end})
        if self.merge_of(line_id).get("by") == "load":
            self.set_merge(line_id, None)  # it has a row of its own again

    def set_merge(self, line_id: str, merge: Optional[dict[str, Any]]) -> None:
        self.change(line_id, merged_into=merge)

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


def reconcile_cadence_lines(
    annual_rows: Iterable[Mapping[str, Any]],
    quarterly_rows: Iterable[Mapping[str, Any]],
    lines: Iterable[Mapping[str, Any]],
) -> LinePlan:
    """Unify single-cadence ``line_id``s when annual and quarterly rows later converge
    onto the same tag (for example, 10-K adopts a new custom tag one filing before 10-Q).

    Returns a :class:`LinePlan` whose ``rows`` are quarterly ``_id`` updates and whose
    ``lines`` are the updated ``company_lines`` docs (annual ``line_id`` survives;
    quarterly ``line_id`` gets ``merged_into`` pointing to the annual ``line_id``).
    """
    a_docs = [r for r in annual_rows if r.get("line_id") and r.get("_id") is not None]
    q_docs = [
        r for r in quarterly_rows if r.get("line_id") and r.get("_id") is not None
    ]
    line_map = {str(d["line_id"]): dict(d) for d in lines if d.get("line_id")}
    if not a_docs or not q_docs or not line_map:
        return LinePlan({}, {})

    smap = build_survivor_map(line_map.values())
    a_by_lid: dict[str, list[Mapping[str, Any]]] = {}
    for r in a_docs:
        a_by_lid.setdefault(survivor(smap, str(r["line_id"])), []).append(r)
    q_by_lid: dict[str, list[Mapping[str, Any]]] = {}
    for r in q_docs:
        q_by_lid.setdefault(survivor(smap, str(r["line_id"])), []).append(r)

    a_only = [
        lid
        for lid, rs in a_by_lid.items()
        if len(rs) == 1 and lid not in q_by_lid and lid in line_map
    ]
    q_only = [
        lid
        for lid, rs in q_by_lid.items()
        if len(rs) == 1 and lid not in a_by_lid and lid in line_map
    ]
    if not a_only or not q_only:
        return LinePlan({}, {})

    def _slot(lid: str) -> tuple:
        ln = line_map[lid]
        bo = ln.get("breakdown_of")
        dim = bool(ln.get("dimension"))
        slc = ln.get("slice") or None
        return (
            ln.get("statement_type"),
            dim,
            survivor(smap, str(bo)) if bo else None,
            _header_slot(ln.get("header"), dim, slc),
            slc,
        )

    def _keys(lid: str, row: Mapping[str, Any]) -> set[str]:
        raw = [row.get("concept"), *(line_map[lid].get("concepts") or [])]
        return {tag_key(c) for c in raw if c}

    candidates: dict[str, list[str]] = {}
    for qlid in q_only:
        qrow = q_by_lid[qlid][0]
        qslot = _slot(qlid)
        qkeys = _keys(qlid, qrow)
        qtags = [
            str(c)
            for c in [qrow.get("concept"), *(line_map[qlid].get("concepts") or [])]
            if c
        ]
        matches = []
        for alid in a_only:
            if _slot(alid) != qslot:
                continue
            arow = a_by_lid[alid][0]
            if not (qkeys & _keys(alid, arow)):
                continue
            atags = [
                str(c)
                for c in [arow.get("concept"), *(line_map[alid].get("concepts") or [])]
                if c
            ]
            if any(
                are_distinct_net_income(qt, at) or are_incompatible_concepts(qt, at)
                for qt in qtags
                for at in atags
            ):
                continue
            matches.append(alid)
        if len(matches) == 1:
            candidates[qlid] = matches

    a_claims = Counter(m[0] for m in candidates.values())
    row_updates: dict[Any, dict[str, Any]] = {}
    changed: dict[str, dict[str, Any]] = {}
    now = datetime.now(timezone.utc)
    for qlid, (alid,) in candidates.items():
        if a_claims[alid] != 1:
            continue
        qrow = q_by_lid[qlid][0]
        aline = dict(line_map[alid])
        qline = dict(line_map[qlid])
        merged_concepts = list(
            dict.fromkeys(
                [*(aline.get("concepts") or []), *(qline.get("concepts") or [])]
            )
        )
        afirst = dict(aline.get("first_period") or {})
        qfirst = (qline.get("first_period") or {}).get("quarterly")
        if qfirst and not afirst.get("quarterly"):
            afirst["quarterly"] = qfirst
        ahidden = dict(aline.get("hidden") or {})
        if (qline.get("hidden") or {}).get("quarterly"):
            ahidden["quarterly"] = True
        qmetrics = qline.get("metrics")
        if isinstance(qmetrics, Mapping) and qmetrics:
            ametrics = dict(aline.get("metrics") or {})
            for mk, mv in qmetrics.items():
                ametrics.setdefault(mk, mv)
            aline["metrics"] = ametrics
        aline.update(concepts=merged_concepts, first_period=afirst, hidden=ahidden)
        qline["merged_into"] = {"line_id": alid, "by": "load", "at": now}
        changed[alid] = aline
        changed[qlid] = qline
        row_updates[qrow["_id"]] = {"line_id": alid}

    return LinePlan(row_updates, changed)
