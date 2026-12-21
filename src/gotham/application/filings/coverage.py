"""Stored side of the breakdown coverage check (D-189)."""

from __future__ import annotations

from typing import Any, Iterable

from gotham.application.normalization.row_naming import (
    line_concepts_map,
    row_extra_concepts,
)
from gotham.domain.concepts.row_identity import owner_row_of
from gotham.domain.statements.coverage import (
    Gap,
    Stored,
    expected_breakdowns,
    missing_breakdowns,
)


def stored_breakdowns(db: Any, cik: str, accession: str) -> list[Stored]:
    """The dimensional rows that hold a value written from this filing, with all
    their values (a later filing may have replaced one)."""
    out: list[Stored] = []
    line_concepts = line_concepts_map(db, cik)
    for kind in ("annual", "quarterly"):
        ids = db[f"concept_values_{kind}"].distinct(
            "concept_id", {"cik": cik, "accession_number": accession}
        )
        if not ids:
            continue
        by_stmt_path: dict[str, dict[str, dict]] = {}
        for doc in db[f"normalized_concepts_{kind}"].find(
            {"cik": cik},
            {"concept": 1, "path": 1, "statement_type": 1, "dimension_concept": 1},
        ):
            p = str(doc.get("path") or "").strip()
            if p:
                by_stmt_path.setdefault(
                    str(doc.get("statement_type") or ""), {}
                ).setdefault(p, doc)
        for row in db[f"normalized_concepts_{kind}"].find(
            {"_id": {"$in": ids}, "dimension_concept": True},
            {
                "concept": 1,
                "line_id": 1,
                "statement_type": 1,
                "path": 1,
                "concept_name": 1,
                "dimension_concept": 1,
            },
        ):
            stmt = str(row.get("statement_type") or "")
            owner = owner_row_of(row, by_stmt_path.get(stmt, {}))
            parent_concept = str(
                (owner or {}).get("concept") or row.get("concept_name") or ""
            )
            values = []
            for v in db[f"concept_values_{kind}"].find({"concept_id": row["_id"]}):
                rp = v.get("reporting_period") or {}
                end = str(rp.get("period_date") or "")[:10]
                if not end and hasattr(rp.get("end_date"), "strftime"):
                    end = rp["end_date"].strftime("%Y-%m-%d")
                if end and isinstance(v.get("value"), (int, float)):
                    values.append((end, float(v["value"])))
            names = (
                str(row.get("concept") or ""),
                *row_extra_concepts(row, line_concepts),
            )
            out.append(
                Stored(
                    stmt,
                    parent_concept.rsplit(":", 1)[-1],
                    names,
                    tuple(values),
                )
            )
    return out


def missing_for_filing(
    db: Any, cik: str, accession: str, statement_docs: Iterable[dict]
) -> tuple[int, list[Gap]]:
    """``(how many breakdowns the filing has, those not stored)``."""
    statements = [
        (
            str(d.get("statement_type") or ""),
            d.get("data", d.get("financial_data", [])) or [],
        )
        for d in statement_docs
    ]
    # the extractor already dropped forecast/scenario/equity-column facts
    expected = expected_breakdowns(statements)
    return len(expected), missing_breakdowns(
        expected, stored_breakdowns(db, cik, accession)
    )


def coverage_lines(total: int, missing: list[Gap], limit: int = 5) -> list[str]:
    """Lines for the load log: nothing when everything is stored."""
    if not missing:
        return []
    kinds = {
        k: sum(1 for g in missing if g.kind == k) for k in ("row", "period", "value")
    }
    parts = ", ".join(
        f"{n} {label}"
        for label, n in (
            ("without a row", kinds["row"]),
            ("without a value for that period", kinds["period"]),
            ("with a different value", kinds["value"]),
        )
        if n
    )

    def one(g: Gap) -> str:
        e = g.expected
        text = f"{e.statement}: {e.parent} / {', '.join(x.rsplit(':', 1)[-1] for x in e.members)}"
        if g.kind != "row":
            text += f" {e.end} ({e.value:,.0f}"
            text += (
                f", stored {g.stored_value:,.0f})"
                if g.stored_value is not None
                else ")"
            )
        return text

    more = f" and {len(missing) - limit} more" if len(missing) > limit else ""
    return [
        f"Breakdown check: {len(missing)} of {total} breakdown(s) in the filing not stored ({parts})",
        "  " + "; ".join(one(g) for g in missing[:limit]) + more,
    ]
