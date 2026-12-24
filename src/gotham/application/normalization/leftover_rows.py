"""Join the rows of one line that a load left apart (D-260).

Runs once per company with the other merges, after its filings are loaded. The rules are
in ``gotham.domain.concepts.leftover_rows``.
"""

from __future__ import annotations

from typing import Any, Callable

from gotham.application.normalization.row_naming import line_concepts_map
from gotham.domain.concepts.labels import (
    CATCH_ALL_LABELS,
    clean_label,
    line_label_key,
)
from gotham.domain.concepts.leftover_rows import (
    LineRow,
    PlacedSlice,
    left_empty,
    misplaced_slices,
    split_lines,
)
from gotham.domain.concepts.printed_lines import (
    PrintedFigure,
    PrintedRow,
    figures_to_move,
)
from gotham.domain.concepts.row_identity import owner_row_of, parent_path_of, slice_key

__all__ = ["join_leftover_rows", "name_breakdowns_after_lines"]

_PARKED = ("404", "555")  # places an admin or a rule moved rows out of the statement to


def _figures(values: Any, cik: str) -> dict[Any, dict[tuple, dict]]:
    found: dict[Any, dict[tuple, dict]] = {}
    for doc in values.find({"cik": cik}):
        period = doc.get("reporting_period") or {}
        found.setdefault(doc.get("concept_id"), {})[
            (period.get("fiscal_year"), period.get("quarter"))
        ] = doc
    return found


def _numbers(docs: dict[tuple, dict]) -> dict[tuple, float]:
    return {
        p: float(d["value"])
        for p, d in docs.items()
        if isinstance(d.get("value"), (int, float))
    }


def _shown(row: dict) -> bool:
    top = str(row.get("path") or "").partition(".")[0]
    return bool(top) and top not in _PARKED and not row.get("hide")


def _is_header(row: dict) -> bool:
    return str(row.get("concept") or "").startswith("custom:") and bool(
        row.get("abstract")
    )


def _slices(rows: list[dict], figures: dict[Any, dict]) -> list[PlacedSlice]:
    by_path: dict[str, dict[str, dict]] = {}
    for row in rows:
        by_path.setdefault(str(row.get("statement_type")), {}).setdefault(
            str(row.get("path")), row
        )
    found = []
    for row in rows:
        line = row.get("concept_name")
        if not row.get("dimension_concept") or not line:
            continue
        owner = owner_row_of(row, by_path[str(row.get("statement_type"))])
        found.append(
            PlacedSlice(
                row["_id"],
                (row.get("statement_type"), line),
                slice_key(row.get("dimension_signature")),
                bool(owner) and (owner or {}).get("concept") == line,
                _numbers(figures.get(row["_id"], {})),
            )
        )
    return found


def _lines(rows: list[dict], figures: dict[Any, dict]) -> list[LineRow]:
    parents = {(r.get("statement_type"), parent_path_of(r.get("path"))) for r in rows}
    found = []
    for row in rows:
        tag = str(row.get("concept") or "")
        if (
            row.get("dimension_concept")
            or row.get("abstract")
            or tag.startswith(("custom:", "system:"))
        ):
            continue
        docs = figures.get(row["_id"], {})
        label = line_label_key(clean_label(row.get("label")))
        found.append(
            LineRow(
                row["_id"],
                str(row.get("statement_type")),
                tag,
                "" if label in CATCH_ALL_LABELS else label,
                # an emptied cell is a figure too: its row is not an empty one
                {p: _numbers({p: d}).get(p, float("nan")) for p, d in docs.items()},
                frozenset(
                    str(d["reported_concept"])
                    for d in docs.values()
                    if d.get("reported_concept")
                ),
                (row.get("statement_type"), row.get("path")) in parents,
                frozenset(_label_key(d.get("reported_label")) for d in docs.values())
                - {""},
                row.get("other_place_of"),
            )
        )
    return found


def name_breakdowns_after_lines(db: Any, cik: str, kind: str) -> int:
    """A breakdown row names the line it stands under by that line's present tag.

    A line that is renamed leaves its breakdown with the old tag, which the company can
    later give to another line (D-274). Only a tag the line is known to have had is
    replaced. Returns the number of rows changed.
    """
    concepts = db[f"normalized_concepts_{kind}"]
    rows = [r for r in concepts.find({"cik": cik}) if _shown(r)]
    by_path: dict[str, dict[str, dict]] = {}
    for row in rows:
        by_path.setdefault(str(row.get("statement_type")), {}).setdefault(
            str(row.get("path")), row
        )
    had = line_concepts_map(db, cik)
    changed = 0
    for row in rows:
        name = row.get("concept_name")
        if not row.get("dimension_concept") or not name:
            continue
        owner = owner_row_of(row, by_path[str(row.get("statement_type"))])
        if not owner or owner.get("concept") in (None, name):
            continue
        if name in had.get(str(owner.get("line_id")), ()):
            concepts.update_one(
                {"_id": row["_id"]}, {"$set": {"concept_name": owner["concept"]}}
            )
            changed += 1
    return changed


def _recalculate_q4(db: Any, cik: str, rows: list[dict]) -> None:
    ids = sorted({str(r["line_id"]) for r in rows if r.get("line_id")})
    if ids:
        db["company_lines"].update_many(
            {"cik": cik, "line_id": {"$in": ids}}, {"$set": {"q4_due": True}}
        )


def _label_key(label: Any) -> str:
    key = line_label_key(clean_label(label))
    return "" if key in CATCH_ALL_LABELS else key


def _put_figures_where_printed(
    values: Any, rows: list[dict], figures: dict[Any, dict]
) -> set[Any]:
    """Move figures to the line they were printed as (D-322); the rows touched."""
    printed = [
        PrintedRow(
            row["_id"],
            (row.get("statement_type"), parent_path_of(row.get("path"))),
            _label_key(row.get("label")),
            {
                period: PrintedFigure(
                    doc["_id"],
                    _numbers({period: doc}).get(period),
                    _label_key(doc.get("reported_label")),
                    str(doc.get("accession_number") or ""),
                    str(doc.get("filing_date") or "")[:10],
                )
                for period, doc in figures.get(row["_id"], {}).items()
            },
        )
        for row in rows
        if not row.get("dimension_concept") and not row.get("abstract")
    ]
    moves = figures_to_move(printed)
    docs = {d["_id"]: d for held in figures.values() for d in held.values()}
    for new, old in moves.restated:
        first = docs[old].get("as_reported")
        if first:
            values.update_one({"_id": new}, {"$set": {"as_reported": first}})
    if moves.dropped:
        values.delete_many({"_id": {"$in": moves.dropped}})
    for figure, row_id in moves.rows:  # a place is free before a figure takes it
        values.update_one({"_id": figure}, {"$set": {"concept_id": row_id}})
    return moves.touched


def join_leftover_rows(
    db: Any, cik: str, kind: str, merge: Callable[[Any, Any, dict[Any, dict]], None]
) -> int:
    """Join the split rows of one cadence and remove the emptied ones.

    ``merge(keep, drop, docs)`` moves the figures of a row to another one.
    Returns the number of empty rows removed.
    """
    concepts, values = db[f"normalized_concepts_{kind}"], db[f"concept_values_{kind}"]

    def read() -> tuple[list[dict], dict[Any, dict]]:
        rows = sorted(concepts.find({"cik": cik}), key=lambda d: str(d["_id"]))
        return [r for r in rows if _shown(r)], _figures(values, cik)

    rows, figures = read()
    touched = _put_figures_where_printed(values, rows, figures)
    _recalculate_q4(db, cik, [r for r in rows if r["_id"] in touched])

    for pairs_of in (
        lambda rows, figures: misplaced_slices(_slices(rows, figures)),
        lambda rows, figures: split_lines(_lines(rows, figures)),
    ):
        rows, figures = read()
        docs = {r["_id"]: r for r in rows}
        for keep, drop in pairs_of(rows, figures):
            _recalculate_q4(db, cik, [docs[keep], docs[drop]])
            merge(keep, drop, docs)

    removed = 0
    while True:  # a line can be empty once the header under it is gone
        rows, figures = read()
        parents = {
            (r.get("statement_type"), parent_path_of(r.get("path"))) for r in rows
        }
        gone = left_empty(_lines(rows, figures)) + [
            r["_id"]
            for r in rows
            if _is_header(r)
            and not figures.get(r["_id"])
            and (r.get("statement_type"), r.get("path")) not in parents
        ]
        if not gone:
            return removed
        concepts.delete_many({"_id": {"$in": gone}})
        removed += len(gone)
