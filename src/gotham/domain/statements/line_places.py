"""Where a line stands in a period, when the totals prove another place (D-324, D-325).

A filer moves a line: a part of "other assets" gets so large that it is printed beside
them. The earlier periods were right as they were, and so are the later ones. The place of
a line is thus a question of the period, and two totals answer it: that of the section and
that of the line beside it. Pure: no I/O.
"""

from __future__ import annotations

from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Optional

from gotham.domain.statements.merged_lines import adds_up
from gotham.domain.statements.rounded import in_millions, is_rounding_of
from gotham.domain.statements.section_totals import Period, Statement

__all__ = ["OtherPlace", "lines_elsewhere", "taken_over"]

#: a sum in one period can be chance
_PROOF = 2


class OtherPlace(NamedTuple):
    #: the row the line is a direct line of in ``periods``
    under: Any
    periods: frozenset[Period]
    #: every figure belongs there: the row itself moves
    whole: bool


class _Votes(NamedTuple):
    under: Any
    beside: Any  # the row whose total has the line in it, or not
    up: bool  # the other place is next to the row above, not under a row beside
    there: set[Period]  # periods that prove the other place
    here: set[Period]  # periods that prove the present one
    #: enough for a line that has a row there already
    likely: frozenset[Period] = frozenset()


def _beside_the_row_above(statement: Statement, line: Any) -> Iterator[_Votes]:
    above = statement.parent(line)
    top = statement.parent(above) if above is not None else None
    if top is None:
        return
    there, here = set(), set()
    beside = statement.lines(top)
    for period, value in statement.figures[line].items():
        total = statement.figures[top].get(period)
        others = statement.at(beside, period)
        if not value or not total or not others.get(above):
            continue
        if adds_up(total, others.values()):
            here.add(period)
        elif adds_up(total, [*others.values(), value]):
            there.add(period)
    yield _Votes(top, above, True, there, here)


def _under_a_row_beside(statement: Statement, line: Any) -> Iterator[_Votes]:
    top = statement.parent(line)
    if top is None:
        return
    for section in statement.lines(top):
        parts = statement.lines(section)
        if section == line or not parts:
            continue
        there, here = set(), set()
        for period, value in statement.figures[line].items():
            total = statement.figures[top].get(period)
            whole = statement.figures[section].get(period)
            if not value or not total:
                continue
            lines = statement.at(statement.lines(top), period)
            have = list(statement.at(parts, period).values())
            if adds_up(total, lines.values()) or adds_up(whole, have):
                here.add(period)  # nothing is lacking there
                continue
            # two totals speak: the section has it too much, the row beside too little
            del lines[line]
            if (
                have
                and adds_up(total, lines.values())
                and adds_up(whole, [*have, value])
            ):
                there.add(period)
        yield _Votes(section, section, False, there, here)


def _in_another_section(statement: Statement, line: Any) -> Iterator[_Votes]:
    """Deferred rent stood in the current liabilities, and years later in the noncurrent
    ones: the first have it too much then, and the others too little (D-335)."""
    top = statement.parent(line)
    if top is None:
        return
    path = statement.paths[line]
    for section in statement.totals():
        near = (line, top, statement.parent(top))
        if section in near or statement.parent(section) == top:
            continue  # the other rules look at those
        if statement.paths[section].startswith(
            (f"{path}.", f"{statement.paths[top]}.")
        ):
            continue
        if statement.paths[section].split(".")[0] != path.split(".")[0]:
            continue  # what customers are owed is as large as what is held for them
        there, here, likely = set(), set(), set()
        for period, value in statement.figures[line].items():
            lines = statement.at(statement.lines(top), period)
            total = statement.figures[top].get(period)
            rest = [v for row, v in lines.items() if row != line]
            if not value or not rest:
                continue
            if adds_up(total, lines.values()):
                if not adds_up(total, rest):
                    here.add(period)
                continue
            have = statement.at(statement.lines(section), period).values()
            whole = statement.figures[section].get(period)
            if adds_up(whole, [*have, value]) and not adds_up(whole, have):
                likely.add(period)
                if have and adds_up(total, rest):
                    there.add(period)
        yield _Votes(section, section, False, there, here, frozenset(likely))


def lines_elsewhere(
    statement: Statement,
    given: Mapping[Any, Mapping[Period, str]],
    mates: Optional[Mapping[Any, Any]] = None,
) -> dict[Any, OtherPlace]:
    """``{line: its other place}`` for lines whose figures prove one.

    The line moved once: the filings that prove the other place all come before or all
    after those that prove the present one, with two periods at least on either side. The
    filing counts and not the period, because a 10-K gives the year before the new way
    too. ``given``: the filing date of each figure. ``mates``: the row a line already has
    in its other place, and the other way round. A figure a new filing gave the wrong one
    of the two needs no more than its own proof.
    """
    found: dict[Any, OtherPlace] = {}
    for line in statement.paths:
        options = [
            *_beside_the_row_above(statement, line),
            *_under_a_row_beside(statement, line),
            *_in_another_section(statement, line),
        ]
        mate = (mates or {}).get(line)
        if mate is not None:
            home = statement.parent(mate)
            for votes in options:
                free = (votes.there | votes.likely) - set(statement.figures[mate])
                if votes.under == home and free:
                    found[line] = OtherPlace(home, frozenset(free), False)
            continue
        proven = []
        for votes in options:
            periods = _periods_there(votes, statement.figures[line], given, line)
            if periods:
                proven.append(
                    OtherPlace(votes.under, frozenset(periods), not votes.here)
                )
        if len(proven) == 1:  # two places prove neither
            found[line] = proven[0]
    return found


def _periods_there(
    votes: _Votes,
    periods: Iterable[Period],
    given: Mapping[Any, Mapping[Period, str]],
    line: Any,
) -> Optional[set[Period]]:
    """The periods on the other side of the move; None when it was no single move."""
    if len(votes.there) < _PROOF:
        return None
    if not votes.here:
        # `lines_to_lift` decides on the way up
        return None if votes.up else set(periods)
    if len(votes.here) < _PROOF:
        return None

    def when(period: Period) -> tuple[str, int, int]:
        year, quarter = period if isinstance(period, tuple) else (period, None)
        dates = given.get(votes.beside, {}), given.get(line, {})
        date = next((d[period] for d in dates if d.get(period)), "")
        return str(date), int(year), int(quarter or 4)

    if min(map(when, votes.there)) > max(map(when, votes.here)):
        first = min(map(when, votes.there))
        return {p for p in periods if when(p) >= first}
    if max(map(when, votes.there)) < min(map(when, votes.here)):
        last = max(map(when, votes.there))
        return {p for p in periods if when(p) <= last}
    return None


def taken_over(
    total: Optional[float],
    lines: Mapping[Any, float],
    restated: Mapping[Any, Iterable[float]],
) -> dict[Any, Any]:
    """``{line: the restated line that has it now}`` in one section of one period (D-325).

    The next 10-K gives other liabilities 6 more and no longer prints the capital leases,
    which were 6. ``restated``: the figures that lines had in earlier filings. With such a
    figure the section adds up, and the line grew since by exactly the smaller one, or by
    it rounded to full millions (D-328).
    """
    if adds_up(total, lines.values()):
        return {}
    found: dict[Any, Any] = {}
    for line, value in lines.items():
        if not value or line in restated:
            continue
        takers = set()
        for row, earlier in restated.items():
            for old in earlier:
                more = lines[row] - old
                if not adds_up(total, {**lines, row: old}.values()):
                    continue
                # figures of one unit are equal or they are not: 17 is not 18
                same = value == more or not (in_millions(value) and in_millions(more))
                if (same and adds_up(value, [more])) or is_rounding_of(
                    lines[row], old + value
                ):
                    takers.add(row)
        if len(takers) == 1 and len(lines) > 2:
            found[line] = takers.pop()
    return found if len(found) == 1 else {}
