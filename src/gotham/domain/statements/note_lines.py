"""What the totals say about the lines a note gives for a section (D-334 to D-336).

A balance sheet prints one line, and a note says what is in it. Not every figure of such a
note is a part of the line: one can be taken off, stand in another section or be told a
second time. Nothing here knows a tag; only sums that are right in one way and wrong in
the other count. Pure: no I/O.
"""

from __future__ import annotations

from itertools import combinations
from typing import Any, Iterable, Mapping, Optional

from gotham.domain.statements.merged_lines import adds_up, is_sum
from gotham.domain.statements.section_totals import Period, Statement

__all__ = [
    "PROOF",
    "inside_the_other_line",
    "lines_of_the_row_beside",
    "taken_off_lines",
]

#: a sum in one period can be chance
PROOF = 2
#: more lines than this that leave together can add up to anything
_TOGETHER = 3


def taken_off_lines(statement: Statement) -> set[Any]:
    """The lines a section's total is less by (D-334).

    "Cash equivalents and securities 1,593, of these cash equivalents 312" stands under
    securities of 1,281. In no period do the two add up to it; the one less the other
    does in several.
    """
    found: set[Any] = set()
    for top in statement.totals():
        lines = statement.lines(top)
        less: dict[Any, int] = {}
        other = fine = 0
        for period, total in statement.figures[top].items():
            parts = {
                row: statement.figures[row][period]
                for row in lines
                if statement.figures[row].get(period)
            }
            if len(parts) < 2 or not total:
                continue
            if adds_up(total, parts.values()):
                fine += 1
                continue
            fits = [
                row
                for row, value in parts.items()
                if value > 0 and adds_up(total, [*parts.values(), -2 * value])
            ]
            if len(fits) == 1:
                less[fits[0]] = less.get(fits[0], 0) + 1
            else:
                other += 1
        if len(less) == 1 and not fine:
            line, proven = less.popitem()
            if proven >= PROOF and proven > other:
                found.add(line)
    return found


def lines_of_the_row_beside(statement: Statement) -> dict[Any, Any]:
    """``{line: the row beside it that it is a part of}`` (D-335).

    "Unrecognized tax benefits" and "accrued interest" stood next to "income taxes
    payable", which has them in it. In one period both totals say so, with the lines that
    leave together; in the others the note of the row beside is not complete and the
    section alone says it.
    """
    found: dict[Any, Any] = {}
    for top in statement.totals():
        lines = statement.lines(top)
        for section in lines:
            parts = statement.lines(section)
            if not parts:
                continue
            strong: set[Any] = set()
            for period, total in statement.figures[top].items():
                leave = _leave_together(statement, top, section, period, total)
                strong |= leave
            for line in strong:
                if _never_needed(statement, top, section, line, strong):
                    found[line] = section
    return found


def _leave_together(
    statement: Statement, top: Any, section: Any, period: Period, total: float
) -> set[Any]:
    here = statement.at(statement.lines(top), period)
    have = list(statement.at(statement.lines(section), period).values())
    whole = statement.figures[section].get(period)
    if not have or adds_up(total, here.values()) or adds_up(whole, have):
        return set()
    free = [row for row, value in here.items() if value and row != section]
    ways = [
        set(rows)
        for size in range(1, _TOGETHER + 1)
        for rows in combinations(free, size)
        if adds_up(total, [v for row, v in here.items() if row not in rows])
        and adds_up(whole, [*have, *(here[row] for row in rows)])
    ]
    return ways[0] if len(ways) == 1 else set()


def _never_needed(
    statement: Statement, top: Any, section: Any, line: Any, group: set[Any]
) -> bool:
    """At least twice the section adds up without the lines, and never with this one."""
    there = 0
    for period, value in statement.figures[line].items():
        total = statement.figures[top].get(period)
        here = statement.at(statement.lines(top), period)
        whole = here.get(section)
        if not value or not total or whole is None:
            continue
        if adds_up(total, here.values()):
            return False
        rest = [v for row, v in here.items() if row not in group]
        there += adds_up(total, rest) and abs(value) <= abs(whole)
    return there >= PROOF


def inside_the_other_line(
    total: Optional[float],
    lines: Mapping[Any, float],
    others: Iterable[Any],
    also: Optional[Mapping[Any, float]] = None,
    known: Iterable[Any] = (),
) -> dict[Any, Any]:
    """``{line: the "other" line it may be in}`` of one section of one period (D-336).

    A filer says in a note that its leases are in the accrued liabilities. The list of
    those has no line for them, and it adds up: they are in what the list calls "other".
    ``others``: the lines called so. ``also``: figures that were emptied. To the last
    digit only, and one period is no proof: see ``PROOF``. ``known``: lines proven to be
    there in other periods, for which the usual rounding is allowed.
    """
    others = [row for row in others if row in lines]
    if len(others) != 1 or len(lines) < 3:
        return {}
    other = others[0]

    def fits(value: float) -> bool:
        return bool(value and lines[other]) and 0 < value / lines[other] <= 1

    known = set(known)
    if adds_up(total, lines.values()):
        return {row: other for row, value in (also or {}).items() if fits(value)}
    return {
        row: other
        for row, value in lines.items()
        if row != other
        and fits(value)
        and len(lines) > 3
        and (adds_up if row in known else is_sum)(
            total, [v for r, v in lines.items() if r != row]
        )
    }
