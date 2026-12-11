"""Merge breakdown rows that are the same breakdown seen through two axes (D-193).

Runs once per company, after its filings are loaded (company stage). Rules live in
``gotham.domain.concepts.duplicate_breakdowns``; this reads the stored rows and values,
applies the merges, and reports how many.
"""

from __future__ import annotations

import logging
from typing import Any

from gotham.application.normalization.member_match import pick_same_member
from gotham.application.normalization.runtime import runtime
from gotham.domain.concepts.dimension_axes import real_axes
from gotham.application.normalization.row_naming import apply_names, row_is_newer
from gotham.domain.concepts.duplicate_breakdowns import (
    BreakdownRow,
    duplicate_pairs,
    single_axis,
)

logger = logging.getLogger(__name__)

_KINDS = ("annual", "quarterly")
_UNSET: Any = object()


def _period(v: dict) -> tuple:
    rp = v.get("reporting_period") or {}
    return (rp.get("fiscal_year"), rp.get("quarter"))


def _member_llm() -> Any:
    try:
        rt = runtime()
        if rt.member_llm_match_enabled():
            return rt.build_llm(format_json=True)
    except Exception as exc:  # noqa: BLE001 - no LLM means no name-differing merge
        logger.debug("breakdown merge LLM unavailable: %s", exc)
    return None


def _meaning_check(concepts: Any, docs: dict, llm: Any) -> Any:
    """``same_meaning(a, b)`` for two rows of different member names (D-212)."""
    if llm is None:
        return None

    def same_meaning(a: BreakdownRow, b: BreakdownRow) -> bool:
        da, db_ = docs[a.id], docs[b.id]
        parent = concepts.find_one({"_id": da.get("concept_id")}, {"label": 1})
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
        for doc in sorted(concepts.find(query), key=lambda d: str(d["_id"])):
            axis = single_axis(doc.get("dimensions"), real_axes)
            if axis is None:
                continue
            vals = {
                _period(v): float(v["value"])
                for v in values.find({"concept_id": doc["_id"]})
                if isinstance(v.get("value"), (int, float))
            }
            docs[doc["_id"]] = doc
            rows.append(
                BreakdownRow(
                    doc["_id"],
                    (doc.get("statement_type"), doc.get("concept_id")),
                    axis[0],
                    # the qualified name: a bare local name hides the namespace
                    str(doc.get("concept") or axis[1]),
                    vals,
                    doc.get("label"),
                )
            )
        for keep, drop in duplicate_pairs(rows, _meaning_check(concepts, docs, llm)):
            # decided before the values move: afterwards the dropped row holds none
            drop_is_newer = row_is_newer(values, keep, drop)
            have = {_period(v) for v in values.find({"concept_id": keep})}
            for v in list(values.find({"concept_id": drop})):
                if _period(v) not in have:
                    values.update_one({"_id": v["_id"]}, {"$set": {"concept_id": keep}})
                    stats["values_moved"] += 1
            values.delete_many({"concept_id": drop})
            apply_names(concepts, keep, docs[keep], docs[drop], drop_is_newer)
            concepts.delete_one({"_id": drop})
            stats["rows_merged"] += 1
    if stats["rows_merged"]:
        logger.info(
            "merged %d duplicate breakdown row(s) for %s", stats["rows_merged"], cik
        )
    return stats
