"""One breakdown stored twice under different axes (D-193).

A filer may tag the same breakdown on two axes (a segment on the segment axis and on
another axis that happens to carry the same member). That is two rows with one member
and the same numbers. When the member is the same and every period both rows have holds
the same value, they are one breakdown: the rows are merged. A member on two axes with
different numbers is two real breakdowns and stays.

Two differently named members with the same numbers (``us-gaap:GovernmentMember`` on a
customer axis, ``x:GovernmentOperatingSegmentMember`` on the segment axis) merge only
when ``same_meaning`` says they mean the same thing (D-212).

One slice may also be stored twice because the filer changed the prefix of its own
members, or gave the grouping header in one filing and not in the next (D-217). Those
rows need no shared period: the slice itself is the same. They stay apart when a period
both have holds different numbers, or when they sit under two different headers.

Pure rules, no I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from gotham.domain.concepts.dimension_axes import member_stem, same_member
from gotham.domain.concepts.row_identity import SEPARATOR, normalize_axis

__all__ = [
    "BreakdownRow",
    "SliceRow",
    "duplicate_pairs",
    "narrower_duplicates",
    "same_slice_pairs",
]

_AGGREGATES = frozenset(
    {"operatingsegments", "reportablesegments", "allsegments", "eliminations", "total"}
)


@dataclass(frozen=True)
class BreakdownRow:
    id: Any
    parent: Any  # the line item the breakdown belongs to
    axis: str  # the one real axis of the row
    member: str
    values: Mapping[Any, float] = field(default_factory=dict)  # period -> value
    label: Optional[str] = None
    header: Optional[str] = None  # its grouping header
    filed: Optional[tuple[str, str]] = None  # first and last filing date of its figures


@dataclass(frozen=True)
class SliceRow:
    id: Any
    parent: Any
    slice: str  # ``slice_key`` of the row's signature
    header: Optional[str] = None
    values: Mapping[Any, float] = field(default_factory=dict)
    member: str = ""  # the member the row is named by
    line: str = ""  # the tag of the line the row says it breaks down


def same_slice_pairs(rows: list[SliceRow]) -> list[tuple[Any, Any]]:
    """``(keep id, drop id)`` for rows of one line item that hold one slice.

    The row under a grouping header stays, then the one with more values, then the
    first given. Pairs come in the order to apply them; a kept row is compared with the
    values it gained, so a later row that contradicts them stays apart.

    Rows under two different headers are one only when their figures show it: the same
    line, and a period they share with the same number, not zero (D-275).
    """
    groups: dict[tuple, list[SliceRow]] = {}
    for row in rows:
        if row.slice:
            groups.setdefault((row.parent, row.slice), []).append(row)
    pairs: list[tuple[Any, Any]] = []
    for group in groups.values():
        two_headers = len({r.header for r in group if r.header}) > 1
        ranked = sorted(group, key=lambda r: (not r.header, -len(r.values)))
        keep, held = ranked[0], dict(ranked[0].values)
        for row in ranked[1:]:
            shared = set(held) & set(row.values)
            if two_headers and (
                row.line != keep.line or not any(row.values[p] for p in shared)
            ):
                continue
            if all(_same_value(held[p], row.values[p]) for p in shared):
                pairs.append((keep.id, row.id))
                held = {**row.values, **held}
    return pairs


def narrower_duplicates(rows: list[SliceRow]) -> list[tuple[Any, Any]]:
    """``(keep id, drop id)`` where the dropped row only repeats the kept one (D-221).

    Advertising revenue, and advertising revenue *within* the one segment that sells
    it, are two slices with one set of numbers. The narrower row goes when every
    period it holds is on the wider row with the same number, in two periods or more.

    A filer that starts to give only the narrower one continues the line: its other
    periods then all come after the wider row's last one, or before its first (D-286).
    """
    pairs: list[tuple[Any, Any]] = []
    gone: set[Any] = set()
    for wide in sorted(rows, key=lambda r: r.slice.count(SEPARATOR)):
        for narrow in rows:
            if (
                wide.id in gone
                or narrow.id in gone
                or narrow.parent != wide.parent
                or not wide.member
                or narrow.member != wide.member
                or not set(wide.slice.split(SEPARATOR))
                < set(narrow.slice.split(SEPARATOR))
            ):
                continue
            shared = {p: v for p, v in narrow.values.items() if p in wide.values}
            others = [p for p in narrow.values if p not in wide.values]
            repeated = all(
                math.isclose(wide.values[p], v, rel_tol=1e-3) for p, v in shared.items()
            )
            if (
                repeated
                and sum(1 for v in shared.values() if v) >= 2
                and (
                    all(p > max(wide.values) for p in others)
                    or all(p < min(wide.values) for p in others)
                )
            ):
                pairs.append((wide.id, narrow.id))
                gone.add(narrow.id)
    return pairs


def _same_value(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, 1e-3 * max(abs(a), abs(b)))


def _same_numbers(a: BreakdownRow, b: BreakdownRow) -> bool:
    shared = set(a.values) & set(b.values)
    if not shared:
        return False
    if not all(_same_value(a.values[p], b.values[p]) for p in shared):
        return False
    return any(a.values[p] != 0 for p in shared)


def _is_aggregate(row: BreakdownRow) -> bool:
    return member_stem(row.member) in _AGGREGATES


def _on_other_axis(a: BreakdownRow, b: BreakdownRow) -> bool:
    return normalize_axis(a.axis) != normalize_axis(b.axis)


def _same_name(a: BreakdownRow, b: BreakdownRow) -> bool:
    return a.member.lower() == b.member.lower() or same_member(a.member, b.member)


def _moved_axis(a: BreakdownRow, b: BreakdownRow) -> bool:
    """One member that the filer moved to another axis (D-281): never on both in one
    period, and under one header, or on one axis until the other begins."""
    if a.member.lower() != b.member.lower() or not _on_other_axis(a, b):
        return False
    if not (a.values and b.values) or set(a.values) & set(b.values):
        return False
    if not (a.header or b.header):
        return False
    first, second = sorted(
        (sorted(a.values, key=str), sorted(b.values, key=str)), key=lambda p: str(p[0])
    )
    return a.header == b.header or str(first[-1]) < str(second[0])


def _renamed_member(a: BreakdownRow, b: BreakdownRow) -> bool:
    """One member under a new name (D-287): the filer stopped giving the old name before
    it gave the new one, and restated two periods or more with the same numbers."""
    if not (a.filed and b.filed) or _on_other_axis(a, b) or a.header != b.header:
        return False
    if not (a.filed[1] < b.filed[0] or b.filed[1] < a.filed[0]):
        return False
    shared = set(a.values) & set(b.values)
    return _same_numbers(a, b) and sum(1 for p in shared if a.values[p]) >= 2


def duplicate_pairs(
    rows: list[BreakdownRow],
    same_meaning: Optional[Callable[[BreakdownRow, BreakdownRow], bool]] = None,
) -> list[tuple[Any, Any]]:
    """``(keep id, drop id)`` for rows that are one breakdown seen through two axes.

    The row with more values stays; on a tie the first one given (callers pass the
    older first). Rows of one member that the filer moved to another axis are one
    as well (D-281).
    """
    by_parent: dict[Any, list[BreakdownRow]] = {}
    for row in rows:
        by_parent.setdefault(row.parent, []).append(row)

    dropped: dict[Any, Any] = {}
    for group in by_parent.values():
        for i, a in enumerate(group):
            for b in group[i + 1 :]:
                if a.id in dropped or b.id in dropped:
                    continue
                if _is_aggregate(a) or _is_aggregate(b):
                    continue
                moved = _moved_axis(a, b)
                if not moved and not _same_numbers(a, b):
                    continue
                if _same_name(a, b):
                    if not _on_other_axis(a, b):
                        continue
                # a renamed member may sit on any axis; its meaning must agree
                elif not _renamed_member(a, b) and (
                    same_meaning is None or not same_meaning(a, b)
                ):
                    continue
                keep, drop = (b, a) if len(b.values) > len(a.values) else (a, b)
                dropped[drop.id] = keep.id
    return [(keep, drop) for drop, keep in dropped.items()]


def single_axis(dimensions: Any, real_axes_fn: Any) -> Optional[tuple[str, str]]:
    """``(axis, member)`` when a fact has exactly one real axis, else None."""
    real = real_axes_fn(dimensions)
    if len(real) != 1:
        return None
    return next(iter(real.items()))
