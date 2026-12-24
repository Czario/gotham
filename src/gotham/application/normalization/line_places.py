"""Put figures where the totals of their period prove them (D-324 to D-326).

The rules are ``domain/statements/line_places.py``. ``stored`` is one statement of a
company in one cadence, as ``section_totals.py`` reads it; only balance sheets are changed.
"""

from __future__ import annotations

import logging
from math import copysign
import re
from typing import Any, Iterable, Mapping

from gotham.application.normalization.merged_lines import merged_into_another
from gotham.domain.concepts.placement import default_placement
from gotham.domain.statements.line_places import lines_elsewhere, taken_over
from gotham.domain.statements.merged_lines import adds_up
from gotham.domain.statements.rounded import exact_quarters, is_rounding_of

logger = logging.getLogger(__name__)

__all__ = [
    "empty_taken_over",
    "keep_exact",
    "add_second_row",
    "mates_of",
    "move_row",
    "put_in_other_places",
    "refill_needed",
]

_FILING = ("accession_number", "form_type", "filing_date")


def move_row(stored: Any, line: Any, parent_path: Any) -> None:
    """Move a row, with all that stands under it, to the end of another section."""
    old = stored.rows[line]["path"]
    everything = list(stored.concepts.find(stored.scope, {"path": 1, "order_key": 1}))
    new, order_key = default_placement(everything, parent_path)
    for doc in everything:
        path = str(doc.get("path") or "")
        if path != old and not re.match(rf"{re.escape(old)}\.", path):
            continue
        moved = new + path[len(old) :]
        level = moved.count(".")
        fields = {"path": moved, "hierarchy_level": level, "level": level}
        if path == old:
            fields["order_key"] = order_key
        stored.concepts.update_one({"_id": doc["_id"]}, {"$set": fields})


def add_second_row(stored: Any, line: Any, under: Any, tags: Iterable[str] = ()) -> Any:
    """A row for the same line in its other place."""
    # a line id of its own is given afterwards: this is one more line of the statement
    left = {"_id", "line_id", "path", "order_key", "metrics", "created_at", "taken_off"}
    doc = {k: v for k, v in stored.rows[line].items() if k not in left}
    everything = list(stored.concepts.find(stored.scope, {"path": 1, "order_key": 1}))
    doc["path"], doc["order_key"] = default_placement(
        everything, stored.rows[under]["path"]
    )
    doc["hierarchy_level"] = doc["level"] = doc["path"].count(".")
    doc["other_place_of"] = line
    # every tag the line had, so that the rows of both cadences are found to be one line
    names = [*(doc.get("aliases") or []), *tags]
    doc["aliases"] = [n for n in dict.fromkeys(names) if n != doc["concept"]]
    return stored.concepts.insert_one(doc).inserted_id


def mates_of(stored: Any) -> dict[Any, Any]:
    pairs = {
        row: doc["other_place_of"]
        for row, doc in stored.rows.items()
        if doc.get("other_place_of") in stored.rows
    }
    return {**{first: second for second, first in pairs.items()}, **pairs}


def put_in_other_places(stored: Any, line_tags: Mapping[str, Iterable[str]]) -> int:
    """Figures or whole rows moved to the section that needs them (D-324).

    ``line_tags``: the tags of each line, by its line id.
    """
    mates = mates_of(stored)
    given = {
        row: {p: str(doc.get("filing_date") or "")[:10] for p, doc in by_period.items()}
        for row, by_period in stored.docs.items()
    }
    found = lines_elsewhere(stored.statement(), given, mates)
    for line, place in found.items():
        if place.whole:
            # read again: another row may have moved the section this one goes to
            path = stored.concepts.find_one({"_id": place.under})["path"]
            stored.rows[line] = stored.concepts.find_one({"_id": line})
            move_row(stored, line, path)
        else:
            tags = line_tags.get(str(stored.rows[line].get("line_id")), ())
            row = mates.get(line) or add_second_row(stored, line, place.under, tags)
            for period in place.periods:
                if empty := stored.docs.get(row, {}).get(period):
                    # the rule asks for no figure there; an emptied cell gives way
                    stored.values.delete_one({"_id": empty["_id"]})
                stored.values.update_one(
                    {"_id": stored.docs[line][period]["_id"]},
                    {"$set": {"concept_id": row}},
                )
        logger.info(
            "%s: %s stands under %s in %s",
            stored.scope,
            stored.rows[line]["concept"],
            stored.rows[place.under]["concept"],
            "every period" if place.whole else sorted(place.periods, key=str),
        )
    return len(found)


def _earlier_figures(doc: dict[str, Any]) -> list[float]:
    """The figures earlier filings gave, when a later one changed them."""
    if not doc.get("is_revised"):
        return []
    given = [doc.get("as_reported") or {}, *(doc.get("revisions") or [])]
    figures = [d.get("value") for d in given]
    now = doc["value"]
    return [
        float(v)
        for v in dict.fromkeys(figures)
        if isinstance(v, (int, float)) and v != now
    ]


def empty_taken_over(stored: Any) -> list[Any]:
    """The periods of figures emptied because a restated line holds them now (D-325)."""
    emptied: list[Any] = []
    is_cash_flow = stored.scope["statement_type"] == "cashflow"
    for _, period, total, lines in list(stored.sections(stored.statement())):
        if is_cash_flow and period[1] == 4:
            continue  # calculated from the year, which is looked at itself
        docs = {row: stored.docs[row][period] for row in lines}
        restated = {row: old for row in lines if (old := _earlier_figures(docs[row]))}
        for line, taker in taken_over(total, lines, restated).items():
            old, new = (str(docs[r].get("filing_date") or "") for r in (line, taker))
            if not old or old >= new:
                continue  # the filing that restated the one gave the other as well
            by = {name: docs[taker].get(name) for name in _FILING}
            stored.values.update_one(
                {"_id": docs[line]["_id"]}, merged_into_another(docs[line], by)
            )
            emptied.append(period)
            logger.info(
                "%s: %s of %s is in %s now",
                stored.scope,
                stored.rows[line]["concept"],
                period,
                stored.rows[taker]["concept"],
            )
    return emptied


def refill_needed(stored: Any) -> int:
    """Figures emptied as merged into another line that their section needs (D-326)."""
    changed = 0
    statement = stored.statement()
    for top, period, total, lines in stored.sections(statement):
        for row in statement.lines(top):
            doc = stored.docs.get(row, {}).get(period) or {}
            value = (doc.get("merged_away") or {}).get("previous_value")
            if (
                doc.get("value") is not None
                or not value
                or adds_up(total, lines.values())
            ):
                continue
            if not adds_up(total, [*lines.values(), value]):
                continue
            stored.values.update_one(
                {"_id": doc["_id"]},
                {
                    "$set": {"value": value, "is_revised": False},
                    "$unset": {"merged_away": "", "revised_info": ""},
                },
            )
            changed += 1
            break
    return changed


def _in_full_millions(doc: dict[str, Any]) -> bool:
    """The filing itself says so: XBRL gives the precision of every figure.

    A figure that is there again after its own filing was read a second time has it in
    the revision only.
    """
    given = [d for d in doc.get("revisions") or [] if d.get("value") == doc["value"]]
    decimals = doc.get("decimals") or (given[-1].get("decimals") if given else None)
    try:
        return int(decimals or 0) <= -6
    except ValueError:  # INF: exact
        return False


def keep_exact(stored: Any) -> list[Any]:
    """The periods of figures that go back from full millions to the exact ones (D-329).

    Only lines of a section that does not add up are looked at, and its total.
    """
    statement = stored.statement()
    open_cells: set[tuple[Any, Any]] = set()
    for top, period, total, lines in stored.sections(statement):
        if not adds_up(total, lines.values()):
            open_cells |= {(row, period) for row in (top, *lines)}
    back: list[tuple[Any, Any, dict]] = []
    for row in {row for row, _ in open_cells}:
        docs = {
            p: d
            for p, d in stored.docs[row].items()
            if isinstance(d.get("value"), (int, float))
        }
        for period, doc in docs.items():
            if (
                period[1] is None
                and (row, period) in open_cells
                and _in_full_millions(doc)
            ):
                # a filing's own sign is turned to that of the row (D-218)
                exact = [
                    {**r, "value": copysign(r["value"], doc["value"])}
                    for r in doc.get("revisions") or []
                    if isinstance(r.get("value"), (int, float))
                    and is_rounding_of(abs(doc["value"]), abs(r["value"]))
                ]
                if exact:
                    back.append((row, period, exact[-1]))
        for year in {p[0] for p in docs if p[1] in (1, 2, 3)}:
            quarters = {q: docs[(year, q)] for q in (1, 2, 3) if (year, q) in docs}
            if not any((row, (year, q)) in open_cells for q in quarters):
                continue
            firsts = {q: d.get("as_reported") or d for q, d in quarters.items()}
            found = exact_quarters(
                {q: float(d["value"]) for q, d in quarters.items()},
                {
                    q: float(first["value"])
                    for q, first in firsts.items()
                    if isinstance(first.get("value"), (int, float))
                },
                [
                    q
                    for q, d in quarters.items()
                    if _in_full_millions(d) and d["value"] != firsts[q].get("value")
                ],
            )
            back += [
                (row, (year, q), {**firsts[q], "value": value})
                for q, value in found.items()
            ]
    for row, period, first in back:
        doc = stored.docs[row][period]
        stored.values.update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    "value": first["value"],
                    **{name: first[name] for name in _FILING if first.get(name)},
                    "is_revised": first["value"]
                    != (doc.get("as_reported") or first).get("value"),
                    "rounded_later": {
                        "value": doc["value"],
                        "accession_number": doc.get("accession_number"),
                    },
                },
                "$unset": dict.fromkeys(
                    ("revised_info", "source", "derived", "decimals"), ""
                ),
            },
        )
        logger.info(
            "%s: %s of %s stays exact, a later filing gives it in full millions",
            stored.scope,
            stored.rows[row]["concept"],
            period,
        )
    return [period for _, period, _ in back]
