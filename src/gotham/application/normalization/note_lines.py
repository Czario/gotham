"""Store what the totals say about the lines of a note (D-334 to D-336).

The rules are ``domain/statements/note_lines.py``. ``stored`` is one statement of a
company in one cadence, see ``section_totals.py``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from gotham.application.normalization.line_places import (
    add_second_row,
    mates_of,
    move_row,
)
from gotham.application.normalization.merged_lines import merged_into_another
from gotham.domain.concepts.labels import clean_label, line_label_key
from gotham.domain.statements.merged_lines import adds_up, proven_by_column
from gotham.domain.statements.note_lines import (
    PROOF,
    inside_the_other_line,
    lines_of_the_row_beside,
    taken_off_lines,
)
from gotham.domain.statements.section_totals import Statement

logger = logging.getLogger(__name__)

__all__ = [
    "empty_unlisted",
    "follow_other_cadence",
    "keep_places",
    "mark_taken_off",
    "move_to_their_section",
    "put_under_the_other_line",
]


def mark_taken_off(stored: Any) -> int:
    """``taken_off`` on the rows their section is less by; the figures stay as filed."""
    statement = stored.statement()
    now = taken_off_lines(Statement(statement.paths, statement.figures))
    changed = [
        r for r, d in stored.rows.items() if bool(d.get("taken_off")) != (r in now)
    ]
    for row in changed:
        update = (
            {"$set": {"taken_off": True}}
            if row in now
            else {"$unset": {"taken_off": ""}}
        )
        stored.concepts.update_one({"_id": row}, update)
        logger.info(
            "%s: %s is %s its section",
            stored.scope,
            stored.rows[row]["concept"],
            "taken off" if row in now else "a part of",
        )
    return len(changed)


def _move(stored: Any, moves: dict[Any, Any]) -> int:
    for line, section in moves.items():
        # read again: another row may have moved this one or the section
        for row in (line, section):
            stored.rows[row] = stored.concepts.find_one({"_id": row})
        move_row(stored, line, stored.rows[section]["path"])
        logger.info(
            "%s: %s is a line of %s",
            stored.scope,
            stored.rows[line]["concept"],
            stored.rows[section]["concept"],
        )
    return len(moves)


def move_to_their_section(stored: Any) -> int:
    """Rows that are a part of the row beside them (D-335)."""
    fixed = mates_of(stored)  # a line with a row in two places is settled by period
    moves = lines_of_the_row_beside(stored.statement())
    return _move(stored, {k: v for k, v in moves.items() if k not in fixed})


def keep_places(stored: Any) -> int:
    """A figure written again to a line's first row goes to the place it has.

    The second row has a figure only in the periods in which the line stands there.
    """
    moved = 0
    for row, doc in stored.rows.items():
        first = doc.get("other_place_of")
        for period in set(stored.docs.get(row, {})) & set(stored.docs.get(first, {})):
            stored.values.delete_one({"_id": stored.docs[row][period]["_id"]})
            stored.values.update_one(
                {"_id": stored.docs[first][period]["_id"]},
                {"$set": {"concept_id": row}},
            )
            moved += 1
    return moved


def _put(stored: Any, line: Any, mate: Any, period: Any, value: Any) -> None:
    """Move a figure to the second row; one that was emptied comes back as ``value``."""
    if old := stored.docs.get(mate, {}).get(period):
        stored.values.delete_one({"_id": old["_id"]})
    doc = stored.docs[line][period]
    update: dict[str, Any] = {"$set": {"concept_id": mate}}
    if doc.get("value") is None and value is not None:
        update["$set"] |= {"value": value, "is_revised": False}
        update["$unset"] = {"merged_away": "", "revised_info": ""}
    stored.values.update_one({"_id": doc["_id"]}, update)


def _in_place(statement: Statement, line: Any, period: Any) -> bool:
    """The section the line stands in adds up with it."""
    top = statement.parent(line)
    lines = statement.at(statement.lines(top), period)
    return line in lines and adds_up(statement.figures[top].get(period), lines.values())


def _lacks(statement: Statement, section: Any, line: Any, period: Any) -> bool:
    """The section adds up with the line, and not without it."""
    have = list(statement.at(statement.lines(section), period).values())
    total = statement.figures[section].get(period)
    value = statement.figures[line].get(period)
    if not have or not value:
        return False
    return adds_up(total, [*have, value]) and not adds_up(total, have)


def follow_other_cadence(stored: Any, other: Any) -> int:
    """The balance at a year's end is one cell: it has one place in both cadences.

    ``stored`` follows the lines that ``other`` has a second row of, and any line that is
    lacking where ``other`` has it.
    """
    rows = {str(d["line_id"]): r for r, d in stored.rows.items() if d.get("line_id")}
    theirs, ours = other.statement(), stored.statement()
    mates = mates_of(stored)
    moved = 0
    for second, doc in other.rows.items():
        # a line with one row only has to be lacking there
        single = not doc.get("other_place_of")
        first = other.rows.get(doc.get("other_place_of") or second)
        section = other.rows.get(theirs.parent(second))
        if not first or not section:
            continue
        if single and (theirs.lines(second) or _is_main_total(section)):
            continue  # one line of a note, never a total
        line = rows.get(str(first.get("line_id")))
        under = rows.get(str(section.get("line_id")))
        if line is None or under is None or ours.parent(line) == under:
            continue
        ends = {
            year for year, quarter in other.docs.get(second, {}) if quarter in (4, None)
        }
        periods = [
            p
            for p in stored.docs.get(line, {})
            if p[0] in ends
            and p[1] in (4, None)
            and not _in_place(ours, line, p)
            and (not single or _lacks(ours, under, line, p))
        ]
        mate = mates.get(line)
        if not periods or (mate is not None and ours.parent(mate) != under):
            continue
        if mate is None:
            mate = add_second_row(stored, line, under)
        for period in periods:
            year, quarter = period
            twin = other.docs[second].get((year, None if quarter else 4)) or {}
            _put(stored, line, mate, period, twin.get("value"))
        moved += len(periods)
        logger.info(
            "%s: %s stands under %s in %s, as in the other cadence",
            stored.scope,
            stored.rows[line]["concept"],
            stored.rows[under]["concept"],
            sorted(periods, key=str),
        )
    return moved


def empty_unlisted(stored: Any) -> list[Any]:
    """The periods of lines that a later filing does not list any more (D-337).

    What a filing gave for the period (``given_by``) is the total to the last digit; the
    lines it left out are in others now.
    """
    emptied: list[Any] = []
    for _, period, total, lines in list(stored.sections(stored.statement())):
        docs = {row: stored.docs[row][period] for row in lines}
        filings = {
            f["accession_number"]: f
            for d in docs.values()
            for f in d.get("given_by") or []
        }
        for name, filing in sorted(
            filings.items(), key=lambda f: str(f[1].get("filing_date")), reverse=True
        ):
            column = {r for r, d in docs.items() if name in _given(d)}
            if not proven_by_column(total, lines, column):
                continue
            gone = [row for row, value in lines.items() if value and row not in column]
            for row in gone:
                stored.values.update_one(
                    {"_id": docs[row]["_id"]}, merged_into_another(docs[row], filing)
                )
                logger.info(
                    "%s: %s of %s is in another line now, by %s",
                    stored.scope,
                    stored.rows[row]["concept"],
                    period,
                    name,
                )
            emptied.append(period)
            break
    return emptied


def _given(doc: dict[str, Any]) -> set[str]:
    return {f["accession_number"] for f in doc.get("given_by") or []}


#: the totals of the balance sheet itself. What is too much there can be in any line, and a
#: line can be wrong there; only the list of a note is complete
_MAIN_TOTAL = re.compile(
    r"^(Assets|Liabilities|(Stockholders|Members|Partners|Shareholders)?(Equity|Capital))"
)


def _is_main_total(row: dict[str, Any]) -> bool:
    return bool(_MAIN_TOTAL.match(str(row["concept"]).rpartition(":")[2]))


def _is_other(row: dict[str, Any]) -> bool:
    return line_label_key(clean_label(row.get("label"))).split(" ")[0] == "other"


def _never_merged(stored: Any, rows: Any, period: Any) -> bool:
    """No filing changed a line of the section, so none took another one in."""
    return not any(stored.docs[row][period].get("is_revised") for row in rows)


def put_under_the_other_line(stored: Any) -> int:
    """Figures that are in the "other" line of their section already (D-336)."""
    mates = mates_of(stored)
    statement = stored.statement()
    found: dict[tuple[Any, Any], dict[Any, float]] = {}
    for top, period, total, lines in stored.sections(statement):
        if _is_main_total(stored.rows[top]):
            continue
        emptied = {
            row: float(doc["merged_away"]["previous_value"])
            for row in statement.lines(top)
            if (doc := stored.docs.get(row, {}).get(period) or {}).get("merged_away")
            and doc.get("value") is None
            and doc["merged_away"].get("previous_value")
        }
        if emptied and not _never_merged(stored, lines, period):
            # merged, but into the line it is known to stand under: it can be shown there
            emptied = {row: v for row, v in emptied.items() if row in mates}
        others = [row for row in lines if _is_other(stored.rows[row])]
        inside = inside_the_other_line(total, lines, others, emptied, mates)
        for line, other in inside.items():
            value = emptied[line] if line in emptied else lines[line]
            found.setdefault((line, other), {})[period] = value
    taken: set[Any] = set()
    moved = 0
    for (line, other), periods in sorted(found.items(), key=lambda f: -len(f[1])):
        mate = mates.get(line)
        if mate is None and len(periods) < PROOF:
            continue
        if mate is not None and statement.parent(mate) != other:
            continue  # its other place is a third one
        free = {
            p: v for p, v in periods.items() if (statement.parent(line), p) not in taken
        }
        if not free:
            continue
        if mate is None:
            mate = add_second_row(stored, line, other)
        for period, value in free.items():
            taken.add((statement.parent(line), period))
            _put(stored, line, mate, period, value)
        moved += len(free)
        logger.info(
            "%s: %s is in %s in %s",
            stored.scope,
            stored.rows[line]["concept"],
            stored.rows[other]["concept"],
            sorted(free, key=str),
        )
    return moved
