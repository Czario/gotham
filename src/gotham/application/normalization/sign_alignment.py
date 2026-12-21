"""Give each income statement line of a company one sign convention (D-218).

Runs once per company, after its filings are loaded. The rule is in
``gotham.domain.statements.sign_convention``. The annual and the quarterly row of a
line share one convention, because Q4 is the year less its quarters; a Q4 whose inputs
changed is calculated again.
"""

from __future__ import annotations

import logging
from typing import Any

from gotham.application.normalization.row_naming import (
    line_concepts_map,
    row_extra_concepts,
)
from gotham.domain.concepts.line_survivors import load_survivor_map, survivor
from gotham.domain.statements.sign_convention import aligned_fields, values_to_flip

logger = logging.getLogger(__name__)

__all__ = ["align_sign_conventions"]

_KINDS = ("annual", "quarterly")


def _lines(db: Any, cik: str) -> list[list[tuple[str, Any]]]:
    """``[(kind, row id), ...]`` per line item; rows sharing a ``line_id`` or concept tag are one."""
    line_concepts = line_concepts_map(db, cik, "income")
    smap = load_survivor_map(db, cik)
    lines: list[tuple[set, list[tuple[str, Any]]]] = []
    for kind in _KINDS:
        rows = db[f"normalized_concepts_{kind}"].find(
            {
                "cik": cik,
                "statement_type": "income",
                "dimension_concept": {"$ne": True},
            }
        )
        for row in rows:
            lid = row.get("line_id")
            names = {
                row.get("concept"),
                *([f"lid:{survivor(smap, str(lid))}"] if lid else []),
                *row_extra_concepts(row, line_concepts, smap),
            } - {None, ""}
            members = [(kind, row["_id"])]
            apart = []
            for other_names, other_members in lines:
                if names & other_names:
                    names |= other_names
                    members = other_members + members
                else:
                    apart.append((other_names, other_members))
            lines = [*apart, (names, members)]
    return [members for _, members in lines]


def align_sign_conventions(db: Any, cik: str) -> dict[str, Any]:
    """Align the income lines of one company; returns what changed."""
    changed_years: set[int] = set()
    flipped = 0
    for members in _lines(db, cik):
        home = {}
        docs = []
        for kind, row_id in members:
            for doc in db[f"concept_values_{kind}"].find({"concept_id": row_id}):
                home[doc["_id"]] = kind
                docs.append(doc)
        for doc in values_to_flip(docs):
            db[f"concept_values_{home[doc['_id']]}"].update_one(
                {"_id": doc["_id"]}, {"$set": aligned_fields(doc)}
            )
            flipped += 1
            year = (doc.get("reporting_period") or {}).get("fiscal_year")
            if isinstance(year, int):
                changed_years.add(year)
    if flipped:
        from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

        for year in sorted(changed_years):
            auto_calculate_q4_for_fiscal_year(db, cik, year, statement_types=["income"])
        logger.info("aligned the sign of %d income value(s) for %s", flipped, cik)
    return {"values_aligned": flipped, "years": sorted(changed_years)}
