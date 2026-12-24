"""What a section's own total proves about its lines (D-292 to D-296).

A section is a row and the rows directly under it. Filers change how they present one:
a combined line is split, a subtotal is no longer printed, a year-end line has no quarter.
Each rule here changes something only when the section then adds up to the total the
filing gives, and did not before. Pure: no I/O.
"""

from __future__ import annotations

import re
from collections import defaultdict
from itertools import combinations
from typing import Any, Iterable, Iterator, Mapping, Optional

from gotham.domain.concepts.row_identity import parent_path_of
from gotham.domain.statements.merged_lines import adds_up
from gotham.domain.statements.rounded import in_millions

__all__ = [
    "absorbed_in_the_year",
    "Period",
    "Statement",
    "counted_twice",
    "is_deduction",
    "lines_to_lift",
    "missing_lines",
    "missing_subtotals",
    "replaced_in_the_year",
    "restated_in_part",
    "restated_rests",
    "wrong_signs",
]

Period = Any
_DEDUCTION = re.compile(
    r"Accumulated(Depreciation|Amortization|Impairment)|^Allowance|ValuationAllowance"
    r"|Unamortized\w*Discount|^TreasuryStock"
)
#: a sum in one period can be chance
_PROOF = 2
#: what full millions can leave open in a sum with exact figures
_ROUNDING = 2e6
#: more open lines than this can add up to anything
_CANDIDATES = 8


class Statement:
    """The value rows of one statement in one cadence: where they stand, their figures."""

    def __init__(
        self,
        paths: Mapping[Any, str],
        figures: Mapping[Any, Mapping[Period, float]],
        taken_off: Iterable[Any] = (),
    ) -> None:
        #: lines their section's total is less by (D-334)
        self.taken_off = frozenset(taken_off)
        self.paths = {row: str(path) for row, path in paths.items() if path}
        self.figures = {row: dict(figures.get(row) or {}) for row in self.paths}
        self._row_at = {path: row for row, path in self.paths.items()}
        self._under: dict[Any, list[Any]] = defaultdict(list)
        for row in self.paths:
            above = self.parent(row)
            if above is not None:
                self._under[above].append(row)

    def parent(self, row: Any) -> Optional[Any]:
        return self._row_at.get(parent_path_of(self.paths[row]) or "")

    def lines(self, row: Any) -> list[Any]:
        return self._under.get(row, [])

    def totals(self) -> list[Any]:
        return list(self._under)

    def at(self, rows: Iterable[Any], period: Period) -> dict[Any, float]:
        """The figures of ``rows`` as their section counts them."""
        return {
            row: -figure if row in self.taken_off else figure
            for row in rows
            if (figure := self.figures[row].get(period)) is not None
        }


def _places_above(statement: Statement) -> Iterator[tuple[Any, Any, Any]]:
    """``(line, row above it, the section that row is a line of)``, nearest first: a debt
    that is neither a liability nor equity stood two rows too deep (D-319)."""
    for line in statement.paths:
        above = statement.parent(line)
        while above is not None and (top := statement.parent(above)) is not None:
            yield line, above, top
            above = top


def lines_to_lift(statement: Statement) -> dict[Any, tuple[Any, set[Period]]]:
    """``{line: (the row it stands under, periods that row has it in)}``: lines to put
    next to that row, not under it.

    Goodwill was once told in a note to "goodwill and intangible assets". Now it is a line
    of the balance sheet and the combined line is gone: the section above adds up with
    goodwill and not without it (D-292). Where both have a figure the section must add up
    without the line, whose figure is in the row above then.
    """
    found: dict[Any, tuple[Any, set[Period]]] = {}
    for line, above, top in _places_above(statement):
        if line in found or not any(statement.figures[above].values()):
            continue
        beside = [row for row in statement.lines(top) if row != above]
        inside: set[Period] = set()
        proven = against = 0
        for period, value in statement.figures[line].items():
            total = statement.figures[top].get(period)
            others = list(statement.at(beside, period).values())
            combined = statement.figures[above].get(period)
            if combined is not None:
                without = bool(total) and adds_up(total, [*others, combined])
                if value and total and not without:
                    if adds_up(total, [*others, combined, value]):
                        proven += 1  # the total needs both: one is no part of the other
                        continue
                inside.add(period)
                if total and not without:
                    against += 1
            elif value and total and others:
                if adds_up(total, [*others, value]) and not adds_up(total, others):
                    proven += 1
                else:
                    against += 1
        # the periods the section adds up in with the line inside speak for the place it
        # has: two chances never outvote fourteen of them (D-310)
        there = sum(1 for period in inside if statement.figures[line][period])
        if proven >= _PROOF and proven > max(against, there):
            found[line] = (above, inside)
    return found


def missing_subtotals(
    statement: Statement, closed: Iterable[tuple[Any, Period]] = ()
) -> dict[tuple[Any, Period], dict[Any, float]]:
    """``{(subtotal, period): its lines}`` where the filer no longer prints a subtotal.

    "Other liabilities" was the sum of its two lines in the years before. Now only the two
    are printed, and the section above adds up only with both of them (D-293). One line can
    also be all of it: the filer printed "long-term debt" with the tag of the detail that
    was the same amount in the periods before (D-326). ``closed`` are cells that are empty
    on purpose.
    """
    closed = set(closed)
    found: dict[tuple[Any, Period], dict[Any, float]] = {}
    for subtotal in statement.totals():
        top = statement.parent(subtotal)
        if top is None:
            continue
        lines = statement.lines(subtotal)
        own = statement.figures[subtotal]
        proven = [
            set(parts)
            for period, total in own.items()
            if len(parts := statement.at(lines, period)) > 1
            and adds_up(total, parts.values())
        ]
        alike = [
            line
            for line in lines
            if sum(
                1 for p, v in own.items() if v and statement.figures[line].get(p) == v
            )
            >= _PROOF
        ]
        if len(proven) < _PROOF and not alike:
            continue
        beside = [row for row in statement.lines(top) if row != subtotal]
        for period, total in statement.figures[top].items():
            parts = statement.at(lines, period)
            if period in own or (subtotal, period) in closed or not any(parts.values()):
                continue
            others = list(statement.at(beside, period).values())
            if adds_up(total, others):
                continue
            options = [{row: parts[row]} for row in alike if parts.get(row)]
            if len(proven) >= _PROOF and set(parts) in proven:
                options.insert(0, parts)  # else a part alone is not the subtotal
            for option in options:
                if adds_up(total, [*others, *option.values()]):
                    found[(subtotal, period)] = option
                    break
    return found


def counted_twice(
    total: Optional[float], lines: Mapping[Any, float], filled: Iterable[Any]
) -> set[Any]:
    """The lines a later filing added to an earlier year that already had them (D-294).

    A note of a later 10-K gives goodwill for a year whose balance sheet has goodwill and
    intangible assets in one line. The year added up without it.
    """
    filled = {row for row in filled if lines.get(row)}
    if not filled or adds_up(total, lines.values()):
        return set()
    for extra in (filled, *({row} for row in sorted(filled, key=str))):
        rest = [value for row, value in lines.items() if row not in extra]
        if len(rest) > 1 and adds_up(total, rest):
            return set(extra)
    return set()


def missing_lines(
    total: Optional[float],
    lines: Iterable[float],
    candidates: Mapping[Any, float],
    year: Iterable[float] = (),
) -> set[Any]:
    """The annual lines a fourth quarter lacks: with them it adds up to its total (D-295).

    A candidate's figure is what the year has more than its four quarters: all of it for a
    line the quarters never had, the moved amount for a line that took one over (D-302).
    ``year``: the year's own lines; the quarter is no more exact than they are (D-309).
    """
    have, year = list(lines), list(year)
    wanted = {row: value for row, value in candidates.items() if value}
    if not wanted or adds_up(total, have):
        return set()
    if len(wanted) > _CANDIDATES:
        return set()
    # the fewest lines that explain it; two ways to do so prove neither
    for size in range(1, len(wanted) + 1):
        found = [
            set(rows)
            for rows in combinations(wanted, size)
            if adds_up(total, [*have, *(wanted[row] for row in rows)], year)
        ]
        if found:
            return found[0] if len(found) == 1 else set()
    return set()


def replaced_in_the_year(
    total: Optional[float],
    now: Mapping[Any, float],
    before: Mapping[Any, float],
) -> dict[Any, dict[Any, float]]:
    """``{new line: {the line it replaced: its earlier quarters}}`` of a cash flow section
    (D-311).

    A half-year figure less the first quarter is the second quarter. When the filer puts
    two lines into a new one in the middle of the year, the new line has no first quarter
    and the whole half year was stored as its second one. ``now``: the quarter's lines;
    ``before``: each line's sum over the earlier quarters of the year. The section adds up
    only when what the gone lines had before is taken off, and the direction and the size
    of the money leave one new line for each.
    """
    gone = {row: value for row, value in before.items() if value and row not in now}
    fresh = {row: value for row, value in now.items() if value and row not in before}
    if not gone or not fresh or adds_up(total, now.values()):
        return {}
    if not adds_up(total, [*now.values(), *(-value for value in gone.values())]):
        return {}
    found: dict[Any, dict[Any, float]] = {}
    for way in (1, -1):
        left = {row: value for row, value in gone.items() if value * way > 0}
        size = abs(sum(left.values()))
        takers = [r for r, v in fresh.items() if v * way > 0 and abs(v) >= size]
        if not left:
            continue
        if len(takers) != 1:
            return {}
        found[takers[0]] = left
    return found


def absorbed_in_the_year(
    total: Optional[float],
    now: Mapping[Any, float],
    before: Mapping[Any, float],
    labels: Mapping[Any, tuple[str, str]],
    gone_labels: Mapping[Any, str],
) -> dict[Any, dict[Any, float]]:
    """Like ``replaced_in_the_year``, when a line that was there took the others in (D-330).

    "Acquisitions" and "other" become "acquisitions and other" in the third quarter. The
    figures do not say which line took one in, but its new name does: it is the only one
    that got nearer to the name of the line that is gone. ``labels``: how each line was
    printed in the quarter before and now; ``gone_labels``: how the gone ones were.
    """
    gone = {row: value for row, value in before.items() if value and row not in now}
    if not gone or adds_up(total, now.values()):
        return {}
    if not adds_up(total, [*now.values(), *(-value for value in gone.values())]):
        return {}
    takers = set()
    for row in gone:
        nearer = {
            line
            for line, (old, new) in labels.items()
            if _alike(new, gone_labels.get(row, ""))
            > _alike(old, gone_labels.get(row, ""))
        }
        if len(nearer) != 1:
            return {}
        takers |= nearer
    return {takers.pop(): gone} if len(takers) == 1 else {}


def _alike(one: str, other: str) -> float:
    """The share of words two labels have in common."""
    a, b = set(one.split()), set(other.split())
    return len(a & b) / len(a | b) if a and b else 0.0


def restated_in_part(
    total: Optional[float], now: Mapping[Any, float], filed: Mapping[Any, float]
) -> set[Any]:
    """The quarters to put back to the figure first filed (D-320).

    A later 10-Q moves money out of "other" in the half year and not in the first
    quarter. The half year less the first quarter is then no quarter at all. ``filed``:
    the first figures of lines whose figure of today is such a difference. The fewest of
    them that make the section add up go back, or all of them when several ways do.
    """
    changed = {row: v for row, v in filed.items() if row in now and v != now[row]}
    if total and abs(sum(now.values()) - total) <= _ROUNDING and _in_millions(now):
        return set()  # full millions among exact figures: nothing was moved (D-329)
    if not changed or len(changed) > _CANDIDATES or adds_up(total, now.values()):
        return set()

    def fits(rows: Iterable[Any]) -> bool:
        back = {row: changed[row] for row in rows}
        return adds_up(total, {**now, **back}.values())

    for size in range(1, len(changed) + 1):
        found = [set(rows) for rows in combinations(changed, size) if fits(rows)]
        if len(found) == 1:
            return found[0]
        if found:
            return set(changed) if fits(changed) else set()
    return set()


def _in_millions(lines: Mapping[Any, float]) -> bool:
    figures = [v for v in lines.values() if v]
    full = sum(1 for v in figures if in_millions(v))
    return 0 < full < len(figures)


def is_deduction(tag: str) -> bool:
    """A line that is only ever taken off another: its name says so."""
    return bool(_DEDUCTION.search(tag))


def wrong_signs(
    statement: Statement, deductions: Iterable[Any]
) -> set[tuple[Any, Period]]:
    """``deductions`` stored as an addition in some period (D-296).

    Accumulated amortization is taken off the gross amount in every year but one. In that
    year the section adds up when the sign is turned, and not as it is.
    """
    deductions = set(deductions)
    found: set[tuple[Any, Period]] = set()
    for top in statement.totals():
        lines = statement.lines(top)
        sums = {
            period: (total, parts)
            for period, total in statement.figures[top].items()
            if len(parts := statement.at(lines, period)) > 1
        }
        fine = {
            p for p, (total, parts) in sums.items() if adds_up(total, parts.values())
        }
        for period, (total, parts) in sums.items():
            if period in fine:
                continue
            for line, value in parts.items():
                usual = [
                    parts_[line]
                    for p, (_, parts_) in sums.items()
                    if p in fine and parts_.get(line)
                ]
                if line not in deductions or value <= 0:
                    continue
                if len(usual) < _PROOF or any(u > 0 for u in usual):
                    continue
                if adds_up(total, [*parts.values(), -2 * value]):
                    found.add((line, period))
                    break
    return found


#: a total this system calculates -> the whole and the part it is the rest of
_RESTS = {
    "AssetsNoncurrent": ("Assets", "AssetsCurrent"),
    "LiabilitiesNoncurrent": ("Liabilities", "LiabilitiesCurrent"),
}


def restated_rests(
    figures: Mapping[str, float], parts: Mapping[str, Iterable[float]]
) -> dict[str, float]:
    """``{tag: new value}`` for calculated totals whose inputs were restated (D-297).

    ``figures``: the period's figures by local tag; ``parts``: the lines under each
    calculated total. A 10-K can restate total assets of an earlier quarter without its
    current assets, so the new rest is taken only when it is nearer to its lines.
    """
    found: dict[str, float] = {}
    for tag, (whole, part) in _RESTS.items():
        if not {tag, whole, part} <= set(figures):
            continue
        old, new = figures[tag], round(figures[whole] - figures[part], 6)
        lines = list(parts.get(tag) or ())
        if adds_up(new, [old]) or not lines:
            continue
        if abs(new - sum(lines)) < abs(old - sum(lines)):
            found[tag] = new
    return found
