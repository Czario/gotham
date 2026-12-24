"""Rows of one line that the filings of a load left apart (D-260).

A filing is matched to the stored rows one at a time, so a line whose tag, place or
grouping header changed can end up in two rows. Once every filing is in, the tag each
figure was reported under shows which rows are one. Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import chain
from typing import Any, Iterable, Mapping

from gotham.domain.concepts.line_match import tag_key

__all__ = ["LineRow", "PlacedSlice", "left_empty", "misplaced_slices", "split_lines"]


@dataclass(frozen=True)
class LineRow:
    """A statement line of one cadence with its figures by period."""

    id: Any
    statement: str
    tag: str
    label: str  # as compared: ``line_label_key``; "" when it names no single line
    values: Mapping[Any, float] = field(default_factory=dict)
    reported: frozenset[str] = frozenset()  # tags its figures were reported under
    has_children: bool = False
    printed: frozenset[str] = frozenset()  # labels its figures were printed under
    #: the row of the same line in the place it had before or got later (D-324)
    other_place_of: Any = None


@dataclass(frozen=True)
class PlacedSlice:
    """A breakdown row; ``in_place`` when it stands under the line it is a part of."""

    id: Any
    line: Any  # statement and tag of the line it is a part of
    slice: str
    in_place: bool
    values: Mapping[Any, float] = field(default_factory=dict)


def _agree(a: Mapping[Any, float], b: Mapping[Any, float]) -> bool:
    return all(
        abs(a[p] - b[p]) <= max(1.0, 1e-3 * max(abs(a[p]), abs(b[p])))
        for p in set(a) & set(b)
    )


def misplaced_slices(rows: Iterable[PlacedSlice]) -> list[tuple[Any, Any]]:
    """``(keep, drop)``: a slice under another line than its own joins the row of the
    same slice that stands in its place, unless a shared period contradicts it."""
    groups: dict[tuple[Any, str], list[PlacedSlice]] = {}
    for row in rows:
        if row.line and row.slice:
            groups.setdefault((row.line, row.slice), []).append(row)
    pairs = []
    for group in groups.values():
        home = [r for r in group if r.in_place]
        if len(home) != 1:
            continue
        held = dict(home[0].values)
        for row in group:
            if not row.in_place and _agree(held, row.values):
                pairs.append((home[0].id, row.id))
                held = {**row.values, **held}
    return pairs


def split_lines(rows: Iterable[LineRow]) -> list[tuple[Any, Any]]:
    """``(keep, drop)``: two rows of one label whose figures carry the same tags.

    A filing gives a tag one figure per period, so the same tag and label in other
    periods is the same line. The row with more figures stays. A row that got a new label
    since is known by its tag and the label its earlier figures were printed under.
    """
    by_label: dict[tuple[str, str], list[LineRow]] = {}
    by_tag: dict[tuple[str, str], list[LineRow]] = {}
    for row in rows:
        if row.values and row.reported:
            if row.label:
                by_label.setdefault((row.statement, row.label), []).append(row)
            by_tag.setdefault((row.statement, tag_key(row.tag)), []).append(row)
    pairs: list[tuple[Any, Any]] = []
    used: set[Any] = set()
    for group in chain(by_label.values(), by_tag.values()):
        ranked = sorted(
            (r for r in group if r.id not in used), key=lambda r: -len(r.values)
        )
        if len(ranked) < 2:
            continue
        keep, held = ranked[0], dict(ranked[0].values)
        tags = {tag_key(t) for t in keep.reported}
        for row in ranked[1:]:
            if row.other_place_of == keep.id or keep.other_place_of == row.id:
                continue
            theirs = {tag_key(t) for t in row.reported}
            if row.has_children or not theirs <= tags or not _agree(held, row.values):
                continue
            if row.label != keep.label and not (
                row.label and keep.label and row.printed & keep.printed
            ):
                continue
            pairs.append((keep.id, row.id))
            used |= {keep.id, row.id}
            held = {**row.values, **held}
    return pairs


def left_empty(rows: Iterable[LineRow]) -> list[Any]:
    """Rows without a figure or a child whose tag's figures are all in another row."""
    rows = list(rows)
    elsewhere = {
        (r.statement, tag_key(t)) for r in rows if r.values for t in r.reported
    }
    return [
        r.id
        for r in rows
        if not r.values
        and not r.has_children
        and (r.statement, tag_key(r.tag)) in elsewhere
    ]
