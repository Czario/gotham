"""Figures that stand on another line than the one they were printed as (D-322).

A filer can use the tag of one line for another one in its 10-Qs and turn back in its
10-K. The figures then follow the tag: "Other long-term liabilities" stands on the row of
"Accrued liabilities", and the accrued liabilities get a second row of the same label.
Each figure keeps the label it was printed under, which shows where it belongs. The rule
knows no tag and no label. Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Hashable, Iterable, Mapping, Optional

__all__ = ["Moves", "PrintedFigure", "PrintedRow", "figures_to_move"]


@dataclass(frozen=True)
class PrintedFigure:
    id: Any
    value: Optional[float]  # None: a later filing merged it into another line
    label: str  # as printed for this period; "" when it names no single line
    filing: str = ""
    filed: str = ""


@dataclass(frozen=True)
class PrintedRow:
    id: Any
    place: Hashable  # statement and the line above: only neighbours exchange figures
    label: str
    figures: Mapping[Any, PrintedFigure] = field(default_factory=dict)


@dataclass
class Moves:
    rows: list[tuple[Any, Any]] = field(
        default_factory=list
    )  # (figure, row it goes to)
    dropped: list[Any] = field(default_factory=list)
    #: the newer figure of a period -> the older one, which is what was first reported
    restated: list[tuple[Any, Any]] = field(default_factory=list)
    touched: set[Any] = field(default_factory=set)


def _same(a: Optional[float], b: Optional[float]) -> bool:
    return a is not None and b is not None and abs(a - b) <= max(1.0, 1e-3 * abs(a))


def _two_lines(a: PrintedRow, b: PrintedRow) -> bool:
    """One filing printed both with different figures: two lines of one label."""
    return any(
        a.figures[p].filing == b.figures[p].filing
        and a.figures[p].label == b.figures[p].label
        and not _same(a.figures[p].value, b.figures[p].value)
        for p in set(a.figures) & set(b.figures)
    )


def figures_to_move(rows: Iterable[PrintedRow]) -> Moves:
    """What to move so that each figure stands on the line it was printed as.

    Only where three things say so together: a row holds a figure printed under the label
    of exactly one neighbour, that neighbour has no other figure for the period, and a
    second row of the first label holds what was printed under it.
    """
    by_label: dict[tuple[Hashable, str], list[PrintedRow]] = {}
    for row in rows:
        if row.label:
            by_label.setdefault((row.place, row.label), []).append(row)

    moves = Moves()
    for (place, label), pair in by_label.items():
        if len(pair) != 2 or _two_lines(*pair):
            continue
        line, second = sorted(pair, key=lambda r: -len(r.figures))
        both = sorted(set(line.figures) & set(second.figures), key=str)
        found = Moves()
        for period in both:
            wrong, right = line.figures[period], second.figures[period]
            homes = by_label.get((place, wrong.label), [])
            if wrong.label == label or right.label != label or len(homes) != 1:
                continue
            held = homes[0].figures.get(period)
            if held is None:
                found.rows.append((wrong.id, homes[0].id))
            elif wrong.value is None or _same(held.value, wrong.value):
                found.dropped.append(wrong.id)
            else:
                continue
            found.rows.append((right.id, line.id))
            found.touched |= {line.id, second.id, homes[0].id}
        if not found.rows:
            continue
        # the second row is shown to be the same line: of two figures the newer counts
        for period in both:
            a, b = line.figures[period], second.figures[period]
            if a.label != label or b.label != label or _same(a.value, b.value):
                continue
            if a.value is None or b.value is None or a.filed == b.filed:
                continue
            new, old = (a, b) if a.filed > b.filed else (b, a)
            found.restated.append((new.id, old.id))
            found.dropped.append(old.id)
            if new is b:
                found.rows.append((new.id, line.id))
        moves.rows += found.rows
        moves.dropped += found.dropped
        moves.restated += found.restated
        moves.touched |= found.touched
    return moves
