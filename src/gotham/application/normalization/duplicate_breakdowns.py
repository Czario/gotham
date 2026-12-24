"""Merge breakdown rows that are the same breakdown seen through two axes (D-193).

Runs once per company, after its filings are loaded (company stage). Rules live in
``gotham.domain.concepts.duplicate_breakdowns``; this reads the stored rows and values,
applies the merges, and reports how many.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Any

from gotham.application.normalization.leftover_rows import (
    join_leftover_rows,
    name_breakdowns_after_lines,
)
from gotham.application.normalization.member_match import pick_same_member
from gotham.application.normalization.runtime import runtime
from gotham.domain.concepts.dimension_axes import real_axes
from gotham.domain.concepts.row_identity import (
    dimension_signature,
    normalize_member,
    owner_row_of,
    parent_path_of,
    part_of_slice,
    slice_key,
)
from gotham.application.normalization.row_naming import apply_names, row_is_newer
from gotham.domain.concepts.duplicate_breakdowns import (
    BreakdownRow,
    SliceRow,
    duplicate_pairs,
    narrower_duplicates,
    same_slice_pairs,
    single_axis,
)

logger = logging.getLogger(__name__)

_KINDS = ("annual", "quarterly")
_UNSET: Any = object()


def _period(v: dict) -> tuple:
    rp = v.get("reporting_period") or {}
    return (rp.get("fiscal_year"), rp.get("quarter"))


def _filed(values: list[dict]) -> Any:
    """First and last filing date of the reported figures of a row, or None."""
    dates = [
        str(v.get("filing_date") or "")[:10]
        for v in values
        if v.get("source") != "auto_q4_from_annual"
    ]
    return (min(dates), max(dates)) if dates and all(dates) else None


def _member_llm() -> Any:
    try:
        rt = runtime()
        if rt.member_llm_match_enabled():
            return rt.build_llm(format_json=True)
    except Exception as exc:  # noqa: BLE001 - no LLM means no name-differing merge
        logger.debug("breakdown merge LLM unavailable: %s", exc)
    return None


def _by_stmt_path(concepts: Any, cik: str) -> dict[str, dict[str, dict]]:
    """Index all rows of ``cik`` by ``(statement_type, path)`` for owner lookup."""
    by_stmt: dict[str, dict[str, dict]] = {}
    for doc in concepts.find({"cik": cik}):
        path = str(doc.get("path") or "").strip()
        if path:
            by_stmt.setdefault(str(doc.get("statement_type") or ""), {}).setdefault(
                path, doc
            )
    return by_stmt


def _owner_key(doc: dict, by_stmt_path: dict[str, dict[str, dict]]) -> Any:
    """Stable owner key for a dimensional row derived purely from ``path``."""
    stmt = str(doc.get("statement_type") or "")
    owner = owner_row_of(doc, by_stmt_path.get(stmt, {}))
    if owner is not None:
        return owner.get("_id")
    return parent_path_of(doc.get("path"))


def _meaning_check(
    by_stmt_path: dict[str, dict[str, dict]], docs: dict, llm: Any
) -> Any:
    """``same_meaning(a, b)`` for two rows of different member names (D-212)."""
    if llm is None:
        return None

    def same_meaning(a: BreakdownRow, b: BreakdownRow) -> bool:
        da, db_ = docs[a.id], docs[b.id]
        parent = owner_row_of(
            da, by_stmt_path.get(str(da.get("statement_type") or ""), {})
        )
        return (
            pick_same_member(
                llm,
                parent_label=(parent or {}).get("label"),
                member=str(da.get("concept") or a.member),
                label=da.get("label"),
                signature=f"{a.axis}={a.member}",
                candidates=[db_],
            )
            is not None
        )

    return same_meaning


def _merge_rows(
    concepts: Any, values: Any, keep: Any, drop: Any, docs: dict, stats: dict
) -> None:
    """Move the dropped row's missing periods and names to the kept row; delete it."""
    # decided before the values move: afterwards the dropped row holds none
    drop_is_newer = row_is_newer(values, keep, drop)
    have = {_period(v) for v in values.find({"concept_id": keep})}
    for v in list(values.find({"concept_id": drop})):
        if _period(v) not in have:
            values.update_one({"_id": v["_id"]}, {"$set": {"concept_id": keep}})
            stats["values_moved"] += 1
    values.delete_many({"concept_id": drop})
    changed = apply_names(concepts, keep, docs[keep], docs[drop], drop_is_newer)
    if drop_is_newer and part_of_slice(
        docs[keep].get("dimension_signature"), docs[drop].get("dimension_signature")
    ):
        # the next filing gives the line the way the newest one did (D-286)
        now = {
            name: docs[drop][name]
            for name in (
                "dimension_signature",
                "dimensions",
                "dimension_details",
                "row_key",
            )
            if docs[drop].get(name) is not None
        }
        concepts.update_one({"_id": keep}, {"$set": now})
        changed = {**changed, **now}
    docs[keep] = {**docs[keep], **changed}
    concepts.delete_one({"_id": drop})
    stats["rows_merged"] += 1


def _merge_same_slices(
    concepts: Any,
    values: Any,
    query: dict,
    by_stmt_path: dict[str, dict[str, dict]],
    stats: dict[str, int],
    pairs_of: Any,
) -> None:
    """Join rows of one line item that ``pairs_of`` finds to be one (D-217, D-221)."""
    docs = {d["_id"]: d for d in concepts.find(query)}
    rows = [
        SliceRow(
            doc["_id"],
            (doc.get("statement_type"), _owner_key(doc, by_stmt_path)),
            slice_key(
                doc.get("dimension_signature")
                or dimension_signature(
                    doc.get("dimensions"), doc.get("dimension_details")
                )
            ),
            doc.get("parent_header") or None,
            {
                _period(v): float(v["value"])
                for v in values.find({"concept_id": doc["_id"]})
                if isinstance(v.get("value"), (int, float))
            },
            normalize_member(doc.get("concept")),
            str(doc.get("concept_name") or ""),
        )
        for doc in sorted(docs.values(), key=lambda d: str(d["_id"]))
    ]
    for keep, drop in pairs_of(rows):
        _merge_rows(concepts, values, keep, drop, docs, stats)


def merge_duplicate_breakdowns(db: Any, cik: str, llm: Any = _UNSET) -> dict[str, int]:
    """Merge duplicate breakdown rows of one company; returns counts.

    ``llm`` decides whether two differently named members with the same numbers
    are one breakdown; by default the configured LLM, ``None`` for name-only.
    """
    if llm is _UNSET:
        llm = _member_llm()
    stats = {"rows_merged": 0, "values_moved": 0}
    for kind in _KINDS:
        concepts = db[f"normalized_concepts_{kind}"]
        values = db[f"concept_values_{kind}"]
        rows: list[BreakdownRow] = []
        docs: dict[Any, dict] = {}
        query = {
            "cik": cik,
            "dimension_concept": True,
            "path": {"$nin": [None, "", "404", "555"]},
        }
        renamed = name_breakdowns_after_lines(db, cik, kind)
        if renamed:
            stats["breakdowns_renamed"] = stats.get("breakdowns_renamed", 0) + renamed
        by_stmt_path = _by_stmt_path(concepts, cik)
        _merge_same_slices(
            concepts, values, query, by_stmt_path, stats, same_slice_pairs
        )
        _merge_same_slices(
            concepts, values, query, by_stmt_path, stats, narrower_duplicates
        )
        for doc in sorted(concepts.find(query), key=lambda d: str(d["_id"])):
            axis = single_axis(doc.get("dimensions"), real_axes)
            if axis is None:
                continue
            figures = [
                v
                for v in values.find({"concept_id": doc["_id"]})
                if isinstance(v.get("value"), (int, float))
            ]
            vals = {_period(v): float(v["value"]) for v in figures}
            docs[doc["_id"]] = doc
            rows.append(
                BreakdownRow(
                    doc["_id"],
                    (doc.get("statement_type"), _owner_key(doc, by_stmt_path)),
                    axis[0],
                    # the qualified name: a bare local name hides the namespace
                    str(doc.get("concept") or axis[1]),
                    vals,
                    doc.get("label"),
                    doc.get("parent_header") or None,
                    _filed(figures),
                )
            )
        for keep, drop in duplicate_pairs(
            rows, _meaning_check(by_stmt_path, docs, llm)
        ):
            _merge_rows(concepts, values, keep, drop, docs, stats)

        merge = partial(_merge_rows, concepts, values, stats=stats)
        removed = join_leftover_rows(db, cik, kind, merge)
        if removed:
            stats["empty_rows_removed"] = stats.get("empty_rows_removed", 0) + removed
    if stats["rows_merged"]:
        logger.info(
            "merged %d duplicate breakdown row(s) for %s", stats["rows_merged"], cik
        )
    return stats
