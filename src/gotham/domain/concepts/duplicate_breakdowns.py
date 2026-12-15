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


@dataclass(frozen=True)
class SliceRow:
    id: Any
    parent: Any
    slice: str  # ``slice_key`` of the row's signature
    header: Optional[str] = None
    values: Mapping[Any, float] = field(default_factory=dict)
    member: str = ""  # the member the row is named by


def same_slice_pairs(rows: list[SliceRow]) -> list[tuple[Any, Any]]:
    """``(keep id, drop id)`` for rows of one line item that hold one slice.

    The row under a grouping header stays, then the one with more values, then the
    first given. Pairs come in the order to apply them; a kept row is compared with the
    values it gained, so a later row that contradicts them stays apart.
    """
    groups: dict[tuple, list[SliceRow]] = {}
    for row in rows:
        if row.slice:
            groups.setdefault((row.parent, row.slice), []).append(row)
    pairs: list[tuple[Any, Any]] = []
    for group in groups.values():
        if len({r.header for r in group if r.header}) > 1:
            continue
        ranked = sorted(group, key=lambda r: (not r.header, -len(r.values)))
        keep, held = ranked[0], dict(ranked[0].values)
        for row in ranked[1:]:
            shared = set(held) & set(row.values)
            if all(_same_value(held[p], row.values[p]) for p in shared):
                pairs.append((keep.id, row.id))
                held = {**row.values, **held}
    return pairs


def narrower_duplicates(rows: list[SliceRow]) -> list[tuple[Any, Any]]:
    """``(keep id, drop id)`` where the dropped row only repeats the kept one (D-221).

    Advertising revenue, and advertising revenue *within* the one segment that sells
    it, are two slices with one set of numbers. The narrower row goes when every
    period it holds is on the wider row with the same number, in two periods or more.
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
            repeated = all(
                p in wide.values and math.isclose(wide.values[p], v, rel_tol=1e-3)
                for p, v in narrow.values.items()
            )
            if repeated and sum(1 for v in narrow.values.values() if v) >= 2:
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


def duplicate_pairs(
    rows: list[BreakdownRow],
    same_meaning: Optional[Callable[[BreakdownRow, BreakdownRow], bool]] = None,
) -> list[tuple[Any, Any]]:
    """``(keep id, drop id)`` for rows that are one breakdown seen through two axes.

    The row with more values stays; on a tie the first one given (callers pass the
    older first).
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
                if _is_aggregate(a) or _is_aggregate(b) or not _same_numbers(a, b):
                    continue
                if _same_name(a, b):
                    if not _on_other_axis(a, b):
                        continue
                # a renamed member may sit on any axis; its meaning must agree
                elif same_meaning is None or not same_meaning(a, b):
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
