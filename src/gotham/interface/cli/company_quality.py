"""Read a company's stored income statement and check it (D-185).

Used by ``check_company`` (the script) and, after a load, by the company run, so
the CLI and the worker log say the same thing.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Optional

from gotham.domain.statements.integrity import (
    BLOCKING,
    Finding,
    PeriodValues,
    check_income_statement,
    summarize,
)

__all__ = ["check_company_income", "load_income_series", "quality_lines"]


def _series(db: Any, kind: str, cik: str) -> PeriodValues:
    concepts = {
        d["_id"]: str(d.get("concept") or "").split(":")[-1]
        for d in db[f"normalized_concepts_{kind}"].find(
            {
                "cik": cik,
                "statement_type": "income",
                "dimension_concept": {"$ne": True},
            },
            {"concept": 1},
        )
    }
    out: dict[tuple[int, Optional[int]], dict[str, float]] = {}
    for v in db[f"concept_values_{kind}"].find(
        {
            "cik": cik,
            "statement_type": "income",
            "concept_id": {"$in": list(concepts)},
            "dimension_value": {"$ne": True},
        },
        {"concept_id": 1, "value": 1, "reporting_period": 1},
    ):
        rp = v.get("reporting_period") or {}
        fy, q = rp.get("fiscal_year"), rp.get("quarter")
        if not isinstance(fy, int) or not isinstance(v.get("value"), (int, float)):
            continue
        key = (fy, int(q) if kind == "quarterly" and q else None)
        out.setdefault(key, {})[concepts[v["concept_id"]]] = float(v["value"])
    return out


def load_income_series(db: Any, cik: str) -> tuple[PeriodValues, PeriodValues]:
    """``(annual, quarterly)`` income statement values stored for *cik*."""
    return _series(db, "annual", cik), _series(db, "quarterly", cik)


def _path_key(path: Any) -> tuple[int, ...]:
    try:
        return tuple(int(p) for p in str(path).split("."))
    except ValueError:
        return ()


def non_operating_lines(db: Any, cik: str) -> list[str]:
    """Tags placed between operating income and income before taxes, from the tree."""
    rows = list(
        db["normalized_concepts_quarterly"].find(
            {
                "cik": cik,
                "statement_type": "income",
                "dimension_concept": {"$ne": True},
            },
            {"concept": 1, "path": 1},
        )
    )
    by_name = {
        str(r.get("concept") or "").split(":")[-1]: _path_key(r.get("path"))
        for r in rows
    }
    op = by_name.get("OperatingIncomeLoss")
    pretax = next(
        (
            p
            for n, p in by_name.items()
            if n.startswith("IncomeLossFromContinuingOperationsBeforeIncomeTaxes")
        ),
        None,
    )
    if not op or not pretax or len(op) != len(pretax) or op[:-1] != pretax[:-1]:
        return []
    return [
        n
        for n, p in by_name.items()
        if p and len(p) == len(op) and p[:-1] == op[:-1] and op[-1] < p[-1] < pretax[-1]
    ]


def check_company_income(db: Any, cik: str) -> list[Finding]:
    annual, quarterly = load_income_series(db, cik)
    return check_income_statement(
        annual, quarterly, non_operating=non_operating_lines(db, cik)
    )


def quality_lines(findings: list[Finding], *, limit: int = 3) -> tuple[str, list[str]]:
    """``(level, lines)`` for the run summary: ``level`` is ``"error"`` when anything
    is blocking, ``"ok"`` when there are no findings, else ``"warn"``."""
    if not findings:
        return "ok", ["✓ Data check: the income statement adds up for every period"]
    counts = summarize(findings)
    blocking = [f for f in findings if f.severity == BLOCKING]
    by_code = Counter(f.code for f in findings)
    head = (
        f"Data check: {counts[BLOCKING]} blocking, {counts.get('warning', 0)} warning "
        f"({', '.join(f'{c} x{n}' for c, n in by_code.most_common(4))})"
    )
    pool = blocking or findings
    first_of_each: dict[str, Finding] = {}
    for f in pool:  # one example per kind, so three lines are three different problems
        first_of_each.setdefault(f.code, f)
    shown = list(first_of_each.values())[:limit]
    lines = [("⚠ " if blocking else "• ") + head]
    lines += [f"    {f.period}: {f.message}" for f in shown]
    lines.append(
        "    Full list: python -m gotham.interface.scripts.normalization.check_company --cik <CIK>"
    )
    return ("error" if blocking else "warn"), lines
