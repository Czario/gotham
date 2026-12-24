"""Empty the stored figure of a line that a later filing merged into another (D-255).

The rule is ``domain/statements/merged_lines.py``. The figure first reported stays in
``as_reported`` and ``revisions``; ``merged_away`` names the filing that merged the line.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, NamedTuple, Optional

from gotham.domain.concepts.row_identity import is_polluted_path, parent_path_of
from gotham.domain.statements.merged_lines import merged_away, turned_in_column
from gotham.domain.statements.section_totals import missing_lines

logger = logging.getLogger(__name__)

__all__ = [
    "empty_merged_lines",
    "lines_that_complete",
    "merged_into_another",
    "note_given",
    "second_places",
    "section_values",
    "turn_restated_signs",
]


class Section(NamedTuple):
    total: Optional[float]
    #: {row id: figure}
    lines: dict[Any, float]
    #: what other filings gave as the total before
    earlier_totals: tuple[float, ...] = ()


#: by the path of the total's row
Sections = dict[str, Section]


def _period_values(values: Any, statement: Any, quarter: Optional[int]) -> list[dict]:
    period = {
        "cik": statement.company_cik,
        "statement_type": statement.statement_type,
        "reporting_period.fiscal_year": statement.reporting_period.get("fiscal_year"),
        "dimension_value": {"$ne": True},
    }
    if quarter is not None:
        period["reporting_period.quarter"] = quarter
    return list(values.find(period))


def section_values(
    concepts: Any, values: Any, statement: Any, quarter: Optional[int]
) -> Sections:
    """The stored lines of one period by the section (parent row) they stand under."""
    stored = [
        v
        for v in _period_values(values, statement, quarter)
        if isinstance(v.get("value"), (int, float))
    ]
    figures = {v.get("concept_id"): float(v["value"]) for v in stored}
    earlier = {
        v.get("concept_id"): tuple(
            float(r["value"])
            for r in v.get("revisions") or []
            if isinstance(r.get("value"), (int, float))
        )
        for v in stored
    }
    if not figures:
        return {}
    rows = [
        r
        for r in concepts.find(
            {
                "cik": statement.company_cik,
                "statement_type": statement.statement_type,
                "dimension_concept": {"$ne": True},
            },
            {"concept": 1, "path": 1},
        )
        if r.get("path")
        and r["_id"] in figures
        and not is_polluted_path(r["path"])
        and not str(r.get("concept")).startswith(("system:", "custom:"))
    ]
    totals = {str(r["path"]): r["_id"] for r in rows}
    sections: Sections = {}
    for row in rows:
        parent = parent_path_of(row["path"])
        if parent and parent in totals:
            total = totals[parent]
            section = sections.setdefault(
                parent, Section(figures[total], {}, earlier[total])
            )
            section.lines[row["_id"]] = figures[row["_id"]]
    return sections


def lines_that_complete(
    concepts: Any,
    values: Any,
    statement: Any,
    quarter: Optional[int],
    candidates: Mapping[Any, float],
) -> list[Any]:
    """The rows of ``candidates`` that a period lacks: with their figures the section adds
    up to its total, and not without (D-298)."""
    if not any(candidates.values()):
        return []
    by_section: dict[str, dict[Any, float]] = {}
    for row in concepts.find({"_id": {"$in": list(candidates)}}, {"path": 1}):
        parent = parent_path_of(row.get("path"))
        if parent and not is_polluted_path(row["path"]):
            by_section.setdefault(parent, {})[row["_id"]] = candidates[row["_id"]]
    found: list[Any] = []
    for path, section in section_values(concepts, values, statement, quarter).items():
        lacking = {
            row: value
            for row, value in by_section.get(path, {}).items()
            if row not in section.lines
        }
        found += missing_lines(section.total, section.lines.values(), lacking)
    return found


def second_places(concepts: Any, stored: Mapping[str, Section]) -> dict[Any, Any]:
    """``{row: its second row}`` of the lines that stand there in this period (D-324)."""
    here = {row for section in stored.values() for row in section.lines}
    return {
        doc["other_place_of"]: doc["_id"]
        for doc in concepts.find(
            {"_id": {"$in": list(here)}, "other_place_of": {"$exists": True}},
            {"other_place_of": 1},
        )
        if doc["other_place_of"] not in here
    }


def note_given(
    values: Any,
    statement: Any,
    quarter: Optional[int],
    column: Iterable[Any],
    filing: Any,
) -> None:
    """Keep on each figure that ``filing`` gave it for an earlier period (D-337)."""
    if statement.statement_type != "balancesheet":
        return
    by = {
        "accession_number": filing.accession_number,
        "form_type": filing.form_type,
        "filing_date": getattr(filing, "filing_date", None),
    }
    own = set(column)
    for doc in _period_values(values, statement, quarter):
        given = doc.get("given_by") or []
        if doc.get("concept_id") in own and by not in given:
            rest = [g for g in given if g["accession_number"] != by["accession_number"]]
            values.update_one({"_id": doc["_id"]}, {"$set": {"given_by": [*rest, by]}})


def merged_into_another(doc: Mapping[str, Any], by: Mapping[str, Any]) -> dict:
    """The update that empties a figure the filing ``by`` reports within another line."""
    names = (
        "value",
        "accession_number",
        "form_type",
        "filing_date",
        "reported_concept",
        "reported_label",
    )
    first = doc.get("as_reported") or {
        name: doc[name] for name in names if doc.get(name) is not None
    }
    return {
        "$set": {
            "value": None,
            "as_reported": first,
            "is_revised": True,
            "merged_away": {
                **by,
                "previous_value": doc["value"],
                "at": datetime.now(timezone.utc),
            },
            "revised_info": {
                "previous_value": first.get("value"),
                "delta": None,
                "delta_pct": None,
                "revised_by_accession": by.get("accession_number"),
                "revised_by_form": by.get("form_type"),
                "revised_filing_date": by.get("filing_date"),
                "revision_source": "comparative_period",
                "revision_type": "RECLASSIFICATION",
                "verification_status": "CONFIRMED",
                "evidence_text": "Now reported within another line: the section adds "
                "up to its total without this one.",
                "evidence_accession": by.get("accession_number"),
            },
        },
        "$unset": {"yoy_growth": "", "qoq_growth": ""},
    }


def turn_restated_signs(
    concepts: Any,
    values: Any,
    statement: Any,
    quarter: Optional[int],
    column: Mapping[Any, float],
    filing: Any,
) -> list[Any]:
    """Turn the lines that ``filing`` gives with the other sign for a reason (D-331)."""
    turned = [
        line
        for section in section_values(concepts, values, statement, quarter).values()
        if (line := turned_in_column(section.total, section.lines, column)) is not None
    ]
    for doc in _period_values(values, statement, quarter):
        if doc.get("concept_id") not in turned:
            continue
        old, now = doc["value"], -doc["value"]
        by = {
            "accession_number": filing.accession_number,
            "form_type": filing.form_type,
            "filing_date": getattr(filing, "filing_date", None),
        }
        first = doc.get("as_reported") or {
            name: doc[name]
            for name in ("value", *by, "reported_concept", "reported_label")
            if doc.get(name) is not None
        }
        values.update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    "value": now,
                    **by,
                    "as_reported": first,
                    "is_revised": True,
                    "source": "comparative_xbrl",
                    "revisions": [
                        *(doc.get("revisions") or [first]),
                        {"value": now, "role": "comparative_revision", **by},
                    ],
                    "revised_info": {
                        "previous_value": old,
                        "delta": now - old,
                        "delta_pct": -2.0,
                        "revised_by_accession": by["accession_number"],
                        "revised_by_form": by["form_type"],
                        "revised_filing_date": by["filing_date"],
                        "revision_source": "comparative_period",
                        "revision_type": "SIGN_CORRECTION",
                        "verification_status": "CONFIRMED",
                        "evidence_text": "The lines of the later filing are its total "
                        "only with this sign.",
                        "evidence_accession": by["accession_number"],
                    },
                },
                "$unset": {"derived": "", "yoy_growth": "", "qoq_growth": ""},
            },
        )
        logger.info(
            "restated sign: %s %s of %s is %s now, by %s",
            statement.company_cik,
            doc.get("reported_concept") or doc.get("concept_id"),
            statement.reporting_period.get("period_date"),
            now,
            filing.accession_number,
        )
    return turned


def empty_merged_lines(
    concepts: Any,
    values: Any,
    statement: Any,
    quarter: Optional[int],
    before: Mapping[str, Section],
    shown: Iterable[Any],
    filing: Any,
    column: Iterable[Any] = (),
) -> list[Any]:
    """Empty the lines ``filing`` merged away for one earlier period; their row ids."""
    if not before:
        return []
    shown, column = set(shown), set(column)
    gone: list[Any] = []
    for path, now_ in section_values(concepts, values, statement, quarter).items():
        old = before.get(path, Section(None, {}))
        gone += merged_away(
            old.total,
            now_.total,
            old.lines,
            now_.lines,
            shown,
            old.earlier_totals,
            column,
        )
    if not gone:
        return []
    by = {
        "accession_number": filing.accession_number,
        "form_type": filing.form_type,
        "filing_date": getattr(filing, "filing_date", None),
    }
    for doc in _period_values(values, statement, quarter):
        if doc.get("concept_id") not in gone or doc.get("value") is None:
            continue
        old = doc["value"]
        values.update_one({"_id": doc["_id"]}, merged_into_another(doc, by))
        logger.info(
            "merged line: %s %s %s emptied for %s (was %s), merged by %s",
            statement.company_cik,
            statement.statement_type,
            doc.get("reported_concept") or doc.get("concept_id"),
            statement.reporting_period.get("period_date"),
            old,
            filing.accession_number,
        )
    return gone
