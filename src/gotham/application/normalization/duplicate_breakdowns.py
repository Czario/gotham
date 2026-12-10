"""Merge breakdown rows that are the same breakdown seen through two axes (D-193).

Runs once per company, after its filings are loaded (company stage). Rules live in
``gotham.domain.concepts.duplicate_breakdowns``; this reads the stored rows and values,
applies the merges, and reports how many.
"""

from __future__ import annotations

import logging
from typing import Any

from gotham.domain.concepts.dimension_axes import real_axes
from gotham.domain.concepts.duplicate_breakdowns import (
    BreakdownRow,
    duplicate_pairs,
    single_axis,
)

logger = logging.getLogger(__name__)

_KINDS = ("annual", "quarterly")


def _period(v: dict) -> tuple:
    rp = v.get("reporting_period") or {}
    return (rp.get("fiscal_year"), rp.get("quarter"))


def merge_duplicate_breakdowns(db: Any, cik: str) -> dict[str, int]:
    """Merge duplicate breakdown rows of one company; returns counts."""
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
                    axis[1],
                    vals,
                )
            )
        for keep, drop in duplicate_pairs(rows):
            have = {_period(v) for v in values.find({"concept_id": keep})}
            for v in list(values.find({"concept_id": drop})):
                if _period(v) not in have:
                    values.update_one({"_id": v["_id"]}, {"$set": {"concept_id": keep}})
                    stats["values_moved"] += 1
            values.delete_many({"concept_id": drop})
            concepts.update_one(
                {"_id": keep},
                {"$addToSet": {"aliases": docs[drop].get("concept")}},
            )
            concepts.delete_one({"_id": drop})
            stats["rows_merged"] += 1
    if stats["rows_merged"]:
        logger.info(
            "merged %d duplicate breakdown row(s) for %s", stats["rows_merged"], cik
        )
    return stats
