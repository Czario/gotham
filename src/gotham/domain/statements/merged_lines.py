"""Lines a later filing merged into another line (D-255).

A filing repeats earlier periods the way it now reports them. When it folds two lines
into one, the earlier period's combined figure is stored, and the old line's own figure
must go, or the statement counts it twice. The section's total proves it:

* before this filing the lines added up to the total with the old line, and
* now they add up to it without the old line, which the filing no longer shows.

Both must hold, so a memo line that was never part of the sum is left alone. Pure: no I/O.
"""

from __future__ import annotations

from typing import Hashable, Iterable, Mapping, Optional

__all__ = ["adds_up", "is_sum", "merged_away", "proven_by_column", "turned_in_column"]

#: how far, of the total, a section with two rounding units may be off
_MIXED_UNITS = 0.005


def _unit(values: Iterable[float]) -> float:
    """The largest of a million, a thousand and one that every figure is a multiple of."""
    figures = [v for v in values if v]
    for unit in (1e6, 1e3):
        if figures and all(abs(v / unit - round(v / unit)) < 1e-6 for v in figures):
            return unit
    return 1.0


def adds_up(
    total: Optional[float], parts: Iterable[float], rounded: Iterable[float] = ()
) -> bool:
    """Do the printed parts make the printed total, but for rounding?

    ``rounded``: the figures the parts were calculated from, when those say how exact
    they are.
    """
    figures = list(parts)
    if not total or not figures:
        return False
    # printed figures are rounded, each by at most half a unit
    share = 1.5 if len(figures) > 3 else 1.0
    slack = _unit([total, *figures]) * share
    # a filer went from thousands to millions, and one period has figures of both kinds:
    # two figures in full millions are no chance (D-309)
    seen = list(rounded) or [total, *figures]
    if slack < 1e6 and sum(1 for v in seen if v and v % 1e6 == 0) > 1:
        slack = max(slack, min(1e6 * share, abs(total) * _MIXED_UNITS))
    elif slack < 1e6 and total and total % 1e6 == 0:
        slack = max(slack, min(5e5, abs(total) * _MIXED_UNITS))  # only the total is
    return abs(sum(figures) - total) <= slack + 1e-6


def is_sum(total: Optional[float], parts: Iterable[float]) -> bool:
    """To the last digit: no rounding is allowed for."""
    return bool(total) and abs(sum(parts) - (total or 0.0)) < 0.5


def proven_by_column(
    total: Optional[float], lines: Mapping[Hashable, float], column: Iterable[Hashable]
) -> bool:
    """The lines one filing gives for a period are its whole section (D-331).

    They are the total to the last digit, and with the other stored lines they are not.
    What the section was before says nothing then: a filer that adopts a new accounting
    rule restates the total, some lines, and drops one.
    """
    own = set(column)
    parts = [v for line, v in lines.items() if line in own and v]
    return len(parts) > 2 and is_sum(total, parts) and not is_sum(total, lines.values())


def turned_in_column(
    total: Optional[float],
    lines: Mapping[Hashable, float],
    column: Mapping[Hashable, float],
) -> Optional[Hashable]:
    """The one line whose figure this filing gives with the other sign, and rightly.

    The same amount with the other sign is mostly another way of printing. Here the lines
    of the filing are the total to the last digit with the new sign, not with the old,
    and with no other line turned (D-331).
    """
    own = {line: v for line, v in lines.items() if line in column and v}
    if len(own) < 3 or is_sum(total, own.values()):
        return None
    found = [
        line
        for line, value in own.items()
        if column[line] == -value and is_sum(total, [*own.values(), -2 * value])
    ]
    return found[0] if len(found) == 1 else None


def merged_away(
    total_before: Optional[float],
    total_after: Optional[float],
    before: Mapping[Hashable, float],
    after: Mapping[Hashable, float],
    shown: Iterable[Hashable],
    earlier_totals: Iterable[float] = (),
    column: Iterable[Hashable] = (),
) -> set[Hashable]:
    """The lines of one section to empty for a period.

    ``before`` and ``after``: the section's stored lines before and after the filing was
    written; ``shown``: the lines this filing reports, for any period. ``earlier_totals``:
    what the total was before other filings restated it. A 10-K can restate a quarter's
    total alone, and the 10-Q a year later its lines (D-291). ``column``: the lines this
    filing gives for this very period.
    """
    if proven_by_column(total_after, after, column):
        # also a line that another note of this filing shows (D-337)
        # but for rounding it can be a part of the total all the same
        own = set(column)
        return {line for line, value in after.items() if value and line not in own}
    kept = set(shown)
    gone = {line for line, value in after.items() if value and line not in kept}
    if not gone or not (kept & set(after)):
        return set()
    if not adds_up(total_after, (v for k, v in after.items() if k not in gone)):
        return set()
    # a line and its counter-entry, dropped together (a tax benefit added and taken out
    # again), are surely no lines of the period now. The sum is the same with them, so it
    # needs no proof from before: another filing may have restated half the lines (D-306)
    figures = [after[line] for line in gone]
    if len(figures) == 2 and sum(figures) == 0:
        return gone
    if not any(adds_up(t, before.values()) for t in (total_before, *earlier_totals)):
        return set()
    # with them the section must be over its total, or they are only no longer shown
    return set() if adds_up(total_after, after.values()) else gone
