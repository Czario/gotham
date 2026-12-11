"""One breakdown stored twice under different axes (D-193).

A filer may tag the same breakdown on two axes (a segment on the segment axis and on
another axis that happens to carry the same member). That is two rows with one member
and the same numbers. When the member is the same and every period both rows have holds
the same value, they are one breakdown: the rows are merged. A member on two axes with
different numbers is two real breakdowns and stays.

Two differently named members with the same numbers (``us-gaap:GovernmentMember`` on a
customer axis, ``x:GovernmentOperatingSegmentMember`` on the segment axis) merge only
when ``same_meaning`` says they mean the same thing (D-212).

Pure rules, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from gotham.domain.concepts.dimension_axes import member_stem, same_member
from gotham.domain.concepts.row_identity import normalize_axis

__all__ = ["BreakdownRow", "duplicate_pairs"]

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
