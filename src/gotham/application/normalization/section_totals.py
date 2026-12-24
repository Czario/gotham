"""Put right what the totals of a company's sections prove wrong (D-292 to D-297).

Runs once per company, after its filings are loaded. The rules are in
``domain/statements/section_totals.py``; here their answers are stored. Every step reads
the rows again, because one step can make the next one's section add up.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Optional

from gotham.application.normalization.line_places import (
    empty_taken_over,
    keep_exact,
    move_row,
    put_in_other_places,
    refill_needed,
)
from gotham.application.normalization.note_lines import (
    empty_unlisted,
    follow_other_cadence,
    keep_places,
    mark_taken_off,
    move_to_their_section,
    put_under_the_other_line,
)
from gotham.application.normalization.row_naming import line_concepts_map
from gotham.domain.concepts.labels import clean_label, line_label_key
from gotham.domain.concepts.line_survivors import load_survivor_map, survivor
from gotham.domain.concepts.placement import place
from gotham.domain.concepts.row_identity import is_polluted_path, parent_path_of
from gotham.domain.statements.derivation import (
    derivation,
    evidence_of,
    replaced_before,
)
from gotham.domain.statements.section_totals import (
    Statement,
    absorbed_in_the_year,
    counted_twice,
    is_deduction,
    lines_to_lift,
    missing_lines,
    missing_subtotals,
    replaced_in_the_year,
    restated_in_part,
    restated_rests,
    wrong_signs,
)
from gotham.domain.statements.sign_convention import aligned_fields

logger = logging.getLogger(__name__)

__all__ = ["settle_sections"]

_KINDS = ("annual", "quarterly")
#: the steps of a balance sheet are repeated while they change something
_PASSES = 4
_SUM_OF_LINES = "sum_of_lines"
#: a figure of a year that another filing than the year's own gave
_FILLED = ("comparative_xbrl", "companyfacts", "companyfacts_reconciliation")


def _period(doc: dict[str, Any]) -> tuple[Any, Any]:
    period = doc.get("reporting_period") or {}
    return period.get("fiscal_year"), period.get("quarter")


class _Stored:
    """One statement of a company in one cadence, as it is stored now."""

    def __init__(self, db: Any, cik: str, statement_type: str, kind: str) -> None:
        self.concepts = db[f"normalized_concepts_{kind}"]
        self.values = db[f"concept_values_{kind}"]
        self.scope = {"cik": cik, "statement_type": statement_type}
        self.rows = {
            r["_id"]: r
            for r in self.concepts.find(
                {**self.scope, "dimension_concept": {"$ne": True}}
            )
            if r.get("path")
            and not is_polluted_path(r["path"])
            and not str(r.get("concept")).startswith(("system:", "custom:"))
        }
        self.docs: dict[Any, dict[Any, dict]] = {}
        for doc in self.values.find({**self.scope, "dimension_value": {"$ne": True}}):
            if doc.get("concept_id") in self.rows and None not in _period(doc)[:1]:
                self.docs.setdefault(doc["concept_id"], {})[_period(doc)] = doc

    def subtotal_is_ours(self, row: Any, period: Any) -> bool:
        derived = (self.docs.get(row, {}).get(period) or {}).get("derived") or {}
        return derived.get("method") == _SUM_OF_LINES

    def statement(self, *, without_ours: bool = False) -> Statement:
        return Statement(
            {row: doc["path"] for row, doc in self.rows.items()},
            {
                row: {
                    period: float(doc["value"])
                    for period, doc in by_period.items()
                    if isinstance(doc.get("value"), (int, float))
                    and not (without_ours and self.subtotal_is_ours(row, period))
                }
                for row, by_period in self.docs.items()
            },
            [row for row, doc in self.rows.items() if doc.get("taken_off")],
        )

    def sections(self, statement: Statement) -> Iterator[tuple[Any, Any, float, dict]]:
        for top in statement.totals():
            for period, total in statement.figures[top].items():
                yield (
                    top,
                    period,
                    total,
                    statement.at(statement.lines(top), period),
                )


def _tag(row: Optional[dict[str, Any]]) -> str:
    return str((row or {}).get("concept") or "").rpartition(":")[2]


def _lift(stored: _Stored) -> int:
    moves = lines_to_lift(stored.statement())
    for line, (above, inside) in moves.items():
        for period in inside:  # the combined line has it in these periods
            stored.values.delete_one({"_id": stored.docs[line][period]["_id"]})
        move_row(stored, line, parent_path_of(stored.rows[above]["path"]))
        logger.info(
            "%s: %s stands next to %s now, not under it",
            stored.scope,
            stored.rows[line]["concept"],
            stored.rows[above]["concept"],
        )
    return len(moves)


def _turn_signs(stored: _Stored) -> int:
    cells = wrong_signs(
        stored.statement(),
        [row for row, doc in stored.rows.items() if is_deduction(_tag(doc))],
    )
    for row, period in cells:
        doc = stored.docs[row][period]
        stored.values.update_one({"_id": doc["_id"]}, {"$set": aligned_fields(doc)})
        logger.info(
            "%s: sign of %s turned in %s", stored.scope, _tag(stored.rows[row]), period
        )
    return len(cells)


def _own_filing(doc: dict[str, Any]) -> Any:
    return (doc.get("as_reported") or doc).get("accession_number")


def _drop_counted_twice(stored: _Stored) -> list[Any]:
    """The periods a figure was removed from."""
    dropped: list[Any] = []
    is_balance_sheet = stored.scope["statement_type"] == "balancesheet"
    for top, period, total, lines in stored.sections(stored.statement()):
        own = _own_filing(stored.docs[top][period])
        filled = [
            row
            for row in lines
            if (
                (source := stored.docs[row][period].get("source")) in _FILLED
                # the year-end balance is the annual one; other Q4s are calculated
                or (source == "auto_q4_from_annual" and is_balance_sheet)
            )
            and _own_filing(stored.docs[row][period]) != own
        ]
        for row in counted_twice(total, lines, filled):
            stored.values.delete_one({"_id": stored.docs[row][period]["_id"]})
            dropped.append(period)
            logger.info(
                "%s: %s of %s is already in another line of that period",
                stored.scope,
                _tag(stored.rows[row]),
                period,
            )
    return dropped


def _restate_rests(stored: _Stored) -> int:
    """AssetsNoncurrent and the like follow the total they are the rest of."""
    statement = stored.statement()
    by_tag: dict[str, Any] = {}
    for row, doc in stored.rows.items():
        by_tag.setdefault(_tag(doc), row)
    changed = 0
    for period in sorted({p for by in stored.docs.values() for p in by}, key=str):
        figures = {
            tag: statement.figures[row][period]
            for tag, row in by_tag.items()
            if period in statement.figures[row]
        }
        parts = {
            tag: statement.at(statement.lines(row), period).values()
            for tag, row in by_tag.items()
        }
        for tag, new in restated_rests(figures, parts).items():
            doc = stored.docs[by_tag[tag]][period]
            if doc.get("source") != "derived_accounting_identity":
                continue
            _revise(stored, doc, new, _latest(stored, period))
            changed += 1
    return changed


def _latest(stored: _Stored, period: Any) -> dict[str, Any]:
    """The newest filing that gave a balance sheet total of the period."""
    totals = ("Assets", "Liabilities")
    docs = [
        by[period]
        for row, by in stored.docs.items()
        if period in by and _tag(stored.rows[row]) in totals
    ]
    return max(docs, key=lambda d: str(d.get("filing_date") or ""), default={})


def _revise(
    stored: _Stored, doc: dict[str, Any], value: float, by: dict[str, Any]
) -> None:
    old = float(doc["value"])
    names = ("accession_number", "form_type", "filing_date")
    filing = {n: by[n] for n in names if by.get(n)}
    first = doc.get("as_reported") or {
        n: doc[n] for n in ("value", *names) if doc.get(n) is not None
    }
    stored.values.update_one(
        {"_id": doc["_id"]},
        {
            "$set": {
                **filing,
                "value": value,
                "as_reported": first,
                "is_revised": True,
                "revised_info": {
                    "previous_value": old,
                    "delta": round(value - old, 6),
                    "delta_pct": round((value - old) / abs(old), 6) if old else None,
                    "revised_by_accession": filing.get("accession_number"),
                    "revised_by_form": filing.get("form_type"),
                    "revised_filing_date": filing.get("filing_date"),
                    "revision_source": "derived_from_revised",
                },
                "revisions": [
                    *(doc.get("revisions") or [first]),
                    {**filing, "value": value, "role": "comparative_revision"},
                ],
            }
        },
    )


def _add_subtotals(stored: _Stored) -> int:
    closed = {
        (row, period)
        for row, by_period in stored.docs.items()
        for period, doc in by_period.items()
        if doc.get("value") is None
    }
    found = missing_subtotals(stored.statement(without_ours=True), closed)
    for row, by_period in stored.docs.items():
        for period, doc in by_period.items():
            if stored.subtotal_is_ours(row, period) and (row, period) not in found:
                stored.values.delete_one({"_id": doc["_id"]})
    changed = 0
    for (row, period), parts in found.items():
        value = sum(parts.values())
        ours = stored.docs.get(row, {}).get(period)
        if ours and ours.get("value") == value:
            continue
        sources = [stored.docs[part][period] for part in parts]
        newest = max(sources, key=lambda d: str(d.get("filing_date") or ""))
        fields = {
            **stored.scope,
            **{
                n: newest[n]
                for n in ("form_type", "accession_number", "filing_date")
                if newest.get(n)
            },
            **{n: newest[n] for n in ("unit", "currency") if newest.get(n)},
            "concept_id": row,
            "reporting_period": newest["reporting_period"],
            "value": value,
            "calculated": True,
            "source": "derived_accounting_identity",
            "derived": derivation(
                _SUM_OF_LINES,
                [
                    {
                        "role": str(stored.rows[part].get("concept")),
                        "value": parts[part],
                        "evidence": evidence_of(stored.docs[part][period]),
                    }
                    for part in parts
                ],
            ),
            "dimension_value": False,
        }
        stored.values.update_one(
            {
                "cik": stored.scope["cik"],
                "concept_id": row,
                "reporting_period.fiscal_year": period[0],
                "reporting_period.quarter": period[1],
            },
            {
                "$set": fields,
                "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )
        changed += 1
    return changed


def _as_filed(doc: dict[str, Any], value: float) -> float:
    first = (doc.get("as_reported") or {}).get("value")
    return float(first) if isinstance(first, (int, float)) else value


def _went_back(doc: dict[str, Any]) -> bool:
    """The same filing restated it before, and the figure went back: it was read again."""
    before = (doc.get("restated_in_part") or {}).get("accession_number")
    return bool(before) and before == doc.get("accession_number")


def _undo_half_restated(stored: _Stored) -> list[int]:
    """The years in which a quarter went back to the figure first filed (D-320)."""
    years: list[int] = []
    statement = stored.statement()
    for _, period, total, lines in list(stored.sections(statement)):
        filed: dict[Any, float] = {}
        for row, value in lines.items():
            doc = stored.docs[row][period]
            if doc.get("source") != "comparative_xbrl":
                continue
            if not doc.get("as_reported"):
                filed[row] = 0.0  # only the later filing has this line
            elif (doc.get("derived") or {}).get(
                "method"
            ) == "quarter_from_ytd" or _went_back(doc):
                filed[row] = _as_filed(doc, value)
        for row in restated_in_part(total, lines, filed):
            doc = stored.docs[row][period]
            years.append(period[0])
            logger.info(
                "%s: %s of %s goes back to what was first filed; the later filing "
                "restates only a part of the year",
                stored.scope,
                _tag(stored.rows[row]),
                period,
            )
            first = doc.get("as_reported")
            if not first:
                stored.values.delete_one({"_id": doc["_id"]})
                continue
            stored.values.update_one(
                {"_id": doc["_id"]},
                {
                    "$set": {
                        "value": first["value"],
                        "accession_number": first.get("accession_number"),
                        "is_revised": False,
                        "restated_in_part": {
                            "value": doc["value"],
                            "accession_number": doc.get("accession_number"),
                            "derived": doc.get("derived")
                            or (doc.get("restated_in_part") or {}).get("derived"),
                        },
                    },
                    "$unset": {"revised_info": "", "source": "", "derived": ""},
                },
            )
    return years


def _labels(
    stored: _Stored, period: tuple[int, int], now: Iterable[Any], before: Iterable[Any]
) -> tuple[dict[Any, tuple[str, str]], dict[Any, str]]:
    """How the lines were printed in the quarter before and in this one, and how those
    that are gone were printed last."""
    year, quarter = period

    def printed(row: Any, last: int) -> str:
        docs = stored.docs.get(row, {})
        found = (docs[(year, q)] for q in range(last, 0, -1) if (year, q) in docs)
        doc = next(found, {})
        return line_label_key(clean_label(doc.get("reported_label")))

    return (
        {
            row: (printed(row, quarter - 1), printed(row, quarter))
            for row in now
            if row in set(before)
        },
        {row: printed(row, quarter - 1) for row in before if row not in set(now)},
    )


def _split_running_totals(stored: _Stored) -> list[int]:
    """The years in which a new line's second or third quarter was the whole half year,
    or nine months, of the lines it replaced (D-311)."""
    years: list[int] = []
    periods = {p for by in stored.docs.values() for p in by if p[1] in (2, 3)}
    for year, quarter in sorted(periods):
        statement = stored.statement()
        for top in statement.totals():
            total = statement.figures[top].get((year, quarter))
            lines = statement.lines(top)
            now = {
                row: float(doc["value"] or 0.0)
                for row in lines
                if (doc := stored.docs.get(row, {}).get((year, quarter)))
            }
            before = {
                row: sum(parts)
                for row in lines
                if (
                    parts := [
                        statement.figures[row][(year, q)]
                        for q in range(1, quarter)
                        if (year, q) in statement.figures[row]
                    ]
                )
            }
            if any(
                replaced_before(evidence_of(stored.docs[row].get((year, quarter - 1))))
                for row in before
            ):  # what went before the last quarter is settled in that one
                last = (year, quarter - 1)
                before = {r: v for r, v in before.items() if last in stored.docs[r]}
            found = replaced_in_the_year(total, now, before) or absorbed_in_the_year(
                total, now, before, *_labels(stored, (year, quarter), now, before)
            )
            for row, replaced in found.items():
                doc = stored.docs[row][(year, quarter)]
                derived = doc.get("derived") or {}
                if derived.get("method") != "quarter_from_ytd":
                    continue
                value = round(now[row] - sum(replaced.values()), 6)
                inputs = [
                    *(derived.get("inputs") or []),
                    *(
                        {
                            "role": f"earlier quarters of {_tag(stored.rows[old])}",
                            "fiscal_year": year,
                            "value": figure,
                            "evidence": {"line_replaced": True},
                        }
                        for old, figure in replaced.items()
                    ),
                ]
                fields = {"value": value, "derived": {**derived, "inputs": inputs}}
                stored.values.update_one({"_id": doc["_id"]}, {"$set": fields})
                doc.update(fields)
                years.append(year)
                logger.info(
                    "%s: %s of %s less the earlier quarters of the lines it replaced",
                    stored.scope,
                    _tag(stored.rows[row]),
                    (year, quarter),
                )
    return years


def _year_end_lines(
    annual: _Stored,
    quarterly: _Stored,
    row_of: dict[str, Any],
    line_of: Any,
    lines: dict[Any, float],
    theirs: Statement,
    section: Any,
    year: int,
) -> dict[Any, float]:
    """The lines of a balance at the year's end that its fourth quarter has no cell for."""
    lacking = {}
    for row, value in lines.items():
        line = line_of(annual.rows[row])
        linked = row_of.get(line)
        if not line or (year, 4) in quarterly.docs.get(linked, {}):
            continue
        if linked is None or theirs.parent(linked) == section:
            lacking[row] = value
    return lacking


def _flat_sections(
    annual: _Stored,
    quarterly: _Stored,
    line_of: Any,
    ours: Statement,
    theirs: Statement,
) -> Iterator[tuple[Any, Any, float, dict]]:
    """The sections of the quarters in a yearly statement that has the same lines, but not
    under their total (D-339)."""
    twin = {line_of(doc): row for row, doc in annual.rows.items() if line_of(doc)}
    for section in theirs.totals():
        top = twin.get(line_of(quarterly.rows[section]))
        if top is None or ours.lines(top):
            continue
        rows = [
            row
            for line in theirs.lines(section)
            if (row := twin.get(line_of(quarterly.rows[line]))) is not None
        ]
        for period, total in ours.figures[top].items():
            yield top, period, total, ours.at(rows, period)


def _add_fourth_quarter_lines(
    db: Any,
    cik: str,
    only: Optional[set[int]] = None,
    statement_type: str = "cashflow",
) -> dict[int, set[Any]]:
    """The lines a fourth quarter lacks, by year: the annual rows whose Q4 is to be
    calculated. A line that only the 10-K has gets a quarterly row for it."""
    annual = _Stored(db, cik, statement_type, "annual")
    quarterly = _Stored(db, cik, statement_type, "quarterly")
    is_balance_sheet = statement_type == "balancesheet"
    smap = load_survivor_map(db, cik)

    def line_of(row: dict[str, Any]) -> str:
        return survivor(smap, str(row["line_id"])) if row.get("line_id") else ""

    row_of = {line_of(doc): row for row, doc in quarterly.rows.items() if line_of(doc)}
    ours, theirs = annual.statement(), quarterly.statement()
    years: dict[int, set[Any]] = {}
    wanted: dict[Any, Any] = {}
    sections = list(annual.sections(ours))
    if statement_type == "income":
        sections += _flat_sections(annual, quarterly, line_of, ours, theirs)
    for top, (year, _), _total, lines in sections:
        section = row_of.get(line_of(annual.rows[top]))
        if section is None or (only is not None and year not in only):
            continue
        figures = theirs.figures[section]
        needed = (4,) if is_balance_sheet else (1, 2, 3, 4)
        if not all((year, q) in figures for q in needed):
            continue
        candidates = {}
        if is_balance_sheet:
            candidates = _year_end_lines(
                annual, quarterly, row_of, line_of, lines, theirs, section, year
            )
        for row, value in {} if is_balance_sheet else lines.items():
            line = line_of(annual.rows[row])
            linked = row_of.get(line)
            if not line:
                continue
            quarters = theirs.figures[linked] if linked is not None else {}
            candidates[row] = value - sum(
                quarters.get((year, q), 0.0) for q in (1, 2, 3, 4)
            )
        have = theirs.at(theirs.lines(section), (year, 4))
        if is_balance_sheet and not have:
            continue  # the quarters have no such note at all
        proven = missing_lines(
            figures[(year, 4)], have.values(), candidates, lines.values()
        )
        if not proven:
            # a later 10-Q restated some of the quarters and not the others: as the
            # filings of the year gave them, the figures still belong together (D-312)
            first = [
                _as_filed(quarterly.docs[r][(year, 4)], v) for r, v in have.items()
            ]
            proven = missing_lines(
                figures[(year, 4)], first, candidates, lines.values()
            )
        for row in proven:
            years.setdefault(year, set()).add(row)
            if row_of.get(line_of(annual.rows[row])) is None:
                wanted[row] = section
    names = ("concept", "label", "line_id", "concepts", "aliases")
    for row, section in wanted.items():
        doc = {
            **quarterly.scope,
            **{n: annual.rows[row][n] for n in names if annual.rows[row].get(n)},
            "form_type": "10-Q",
            "abstract": False,
            "hide": False,
            "calculated": False,
            "dimension_concept": False,
        }
        everything = list(quarterly.concepts.find(quarterly.scope))
        place(doc, everything, parent_concept_id=section)
        doc["hierarchy_level"] = doc["level"] = doc["path"].count(".")
        quarterly.concepts.insert_one(doc)
        logger.info("%s: %s gets a row for its fourth quarter", cik, doc["concept"])
    return years


def _on_first_figures(
    db: Any, cik: str, only: Optional[set[int]] = None
) -> dict[int, set[Any]]:
    """The income lines, by year, whose Q4 needs the quarters as they were first filed.

    The 10-Qs of the next year take the gains out of "other" in Q2 and Q3. The year still
    has them in it, so the year less the new quarters is no fourth quarter (D-339).
    """
    annual = _Stored(db, cik, "income", "annual")
    quarterly = _Stored(db, cik, "income", "quarterly")
    smap = load_survivor_map(db, cik)
    rows = {
        survivor(smap, str(doc["line_id"])): row
        for row, doc in annual.rows.items()
        if doc.get("line_id")
    }
    years: dict[int, set[Any]] = {}
    for _, period, total, lines in quarterly.sections(quarterly.statement()):
        if period[1] != 4 or (only is not None and period[0] not in only):
            continue
        first = {}
        for row, value in lines.items():
            line = rows.get(survivor(smap, str(quarterly.rows[row].get("line_id"))))
            if line in annual.docs and period[0] in {y for y, _ in annual.docs[line]}:
                first[row] = _as_filed(quarterly.docs[row][period], value)
        for row in restated_in_part(total, lines, first):
            line = rows[survivor(smap, str(quarterly.rows[row]["line_id"]))]
            years.setdefault(period[0], set()).add(line)
    return years


def settle_fourth_quarters(
    db: Any, cik: str, years: Optional[Iterable[int]] = None
) -> int:
    """Calculate the Q4 figures that only the section totals prove (D-295, D-300, D-302,
    D-339)."""
    from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

    only = None if years is None else set(years)
    done = 0
    for year, first in sorted(_on_first_figures(db, cik, only).items()):
        auto_calculate_q4_for_fiscal_year(
            db,
            cik,
            year,
            statement_types=["income"],
            only_annual_concept_ids={str(row) for row in first},
            as_first_filed=frozenset(first),
        )
        done += 1
    for statement_type in ("cashflow", "income", "balancesheet"):
        due = _add_fourth_quarter_lines(db, cik, only, statement_type)
        for year, rows in sorted(due.items()):
            auto_calculate_q4_for_fiscal_year(
                db,
                cik,
                year,
                statement_types=[statement_type],
                only_annual_concept_ids={str(row) for row in rows},
                proven_in_q4=frozenset(rows),
            )
            done += bool(rows)
    return done


def recalculate_q4(
    db: Any,
    cik: str,
    *,
    mode: str = "default",
    fiscal_years: Optional[list[int]] = None,
    statement_types: Optional[list[str]] = None,
) -> dict[str, Any]:
    """``--cal-q4`` for one company, then the Q4 figures only the sections prove (D-302)."""
    from gotham.application.xbrl_ingest.q4 import calculate_q4_for_company

    result = calculate_q4_for_company(
        db, cik, mode=mode, fiscal_years=fiscal_years, statement_types=statement_types
    )
    chosen = set(statement_types or ("cashflow", "income", "balancesheet"))
    if mode == "default":
        return result
    if "balancesheet" in chosen:
        # the year-end cells were written to the first row of every line again
        settle_sections(db, cik)
    elif chosen:
        settle_fourth_quarters(db, cik, result["fiscal_years"])
    return result


def _settle_balance_sheet(
    db: Any, cik: str, kind: str, emptied: set[int]
) -> dict[str, int]:
    def stored() -> _Stored:
        return _Stored(db, cik, "balancesheet", kind)

    kept = keep_places(stored())
    unlisted = empty_unlisted(stored())
    emptied |= {year for year, _ in unlisted}
    done = {
        "turned": _turn_signs(stored()),
        "less": mark_taken_off(stored()),
        "refilled": refill_needed(stored()),
        "dropped": len(_drop_counted_twice(stored())),
        "merged": len(unlisted) + len(empty_taken_over(stored())),
        "placed": put_in_other_places(stored(), line_concepts_map(db, cik)),
        "lifted": _lift(stored()),
        "restated": _restate_rests(stored()),
        "subtotals": _add_subtotals(stored()),
    }
    done["placed"] += kept + move_to_their_section(stored())
    if not any(done.values()):
        # what is still counted twice when nothing else explains it (D-336)
        done["placed"] += put_under_the_other_line(stored())
    return done


def _refresh_free_cash_flow(db: Any, cik: str) -> None:
    """Free cash flow again where a figure it was calculated from changed (D-343)."""
    from gotham.application.xbrl_ingest.cash_flow_lines import (
        FREE_CASH_FLOW,
        add_cash_flow_lines,
        free_cash_flow,
    )

    stored = _Stored(db, cik, "cashflow", "quarterly")
    by_period: dict[Any, dict[str, float]] = {}
    for row, doc in stored.rows.items():
        for period, cell in stored.docs.get(row, {}).items():
            if isinstance(cell.get("value"), (int, float)):
                by_period.setdefault(period, {})[str(doc["concept"])] = cell["value"]
    # a row of our own is not one of the statement's lines
    row = stored.concepts.find_one({**stored.scope, "concept": FREE_CASH_FLOW})
    cells = stored.values.find({"cik": cik, "concept_id": row["_id"]}) if row else []
    for cell in list(cells):
        year, quarter = period = _period(cell)
        now = free_cash_flow(by_period.get(period, {}))
        if now is not None and now != cell.get("value"):
            add_cash_flow_lines(stored.values, stored.concepts, cik, year, quarter)


def settle_sections(db: Any, cik: str) -> dict[str, int]:
    """Apply every rule to one company; returns how much each changed."""
    from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

    done = {"placed": 0, "merged": 0, "refilled": 0, "exact": 0}
    done["less"] = 0
    done |= {"lifted": 0, "turned": 0, "dropped": 0, "restated": 0, "subtotals": 0}
    years: set[int] = set()

    emptied: set[int] = set()

    def balance_sheet(kind: str) -> None:
        # one step can prove the next, also the other way round
        for _ in range(_PASSES):
            changed = _settle_balance_sheet(db, cik, kind, emptied)
            for step, count in changed.items():
                done[step] += count
            if not any(changed.values()):
                break

    for kind in _KINDS:
        balance_sheet(kind)

        def stored(kind: str = kind) -> _Stored:
            return _Stored(db, cik, "cashflow", kind)

        exact = keep_exact(stored())
        done["exact"] += len(exact)
        done["turned"] += _turn_signs(stored())
        dropped = _drop_counted_twice(stored())
        done["dropped"] += len(dropped)
        merged = empty_taken_over(stored())
        done["merged"] += len(merged)
        years |= {year for year, _ in [*exact, *dropped, *merged]}
        if kind == "quarterly":
            split = _split_running_totals(stored())
            kept = _undo_half_restated(stored())
            done["split"], done["kept"] = len(split), len(kept)
            years |= {*split, *kept}
        done["lifted"] += _lift(stored())
        done["subtotals"] += _add_subtotals(stored())
    for _ in range(_PASSES):
        moves = 0
        for kind, other in (_KINDS, _KINDS[::-1]):
            moved = follow_other_cadence(
                _Stored(db, cik, "balancesheet", kind),
                _Stored(db, cik, "balancesheet", other),
            )
            if moved:
                moves += moved
                balance_sheet(kind)
        done["placed"] += moves
        if not moves:
            break
    if done["placed"]:
        from gotham.application.normalization.filing_lines import keep_lines_of_company
        from gotham.application.normalization.runtime import runtime

        # a row in a second place is a line of its own, the same one in both cadences
        keep_lines_of_company(runtime().company_lines(db), cik)
    for year in sorted(emptied):  # a year-end balance is empty in its Q4 too
        auto_calculate_q4_for_fiscal_year(
            db, cik, year, statement_types=["balancesheet"]
        )
    for year in sorted(years):
        auto_calculate_q4_for_fiscal_year(db, cik, year, statement_types=["cashflow"])
    done["fourth_quarters"] = settle_fourth_quarters(db, cik)
    _refresh_free_cash_flow(db, cik)
    if any(done.values()):
        logger.info("sections of %s settled: %s", cik, done)
    return done
