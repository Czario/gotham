"""Lines of a filing, stored rows and lasting lines, brought together (D-236).

``match_filing_lines`` reads what the rules of ``domain/concepts/line_match.py`` need
(the filing's columns, the stored figures) and returns their decision for the whole
statement. ``keep_company_lines`` gives new rows their ``line_id`` afterwards.
"""

from __future__ import annotations

import logging
from collections import Counter
from types import SimpleNamespace
from typing import Any, Iterable, Optional

from gotham.application.normalization.row_naming import (
    line_concepts_map,
    row_extra_concepts,
)
from gotham.application.normalization.runtime import CompanyLinesRepo, MetricLinesRepo
from gotham.domain.concepts.breakdown_links import plan_breakdown_links
from gotham.domain.concepts.company_line import (
    CADENCES,
    plan_lines,
    reconcile_cadence_lines,
)
from gotham.domain.concepts.crossed_lines import RowTags, crossed_lines
from gotham.domain.concepts.labels import clean_label, line_label_key
from gotham.domain.concepts.line_match import (
    BY_FIGURES,
    FiledLine,
    LineMatch,
    StoredLine,
    match_lines,
)
from gotham.domain.concepts.lost_members import plan_lost_members
from gotham.domain.concepts.row_identity import is_polluted_path, parent_path_of
from gotham.domain.concepts.unique_paths import plan_unique_paths
from gotham.domain.periods.fiscal import is_annual_form
from gotham.domain.statements.models import StatementBundle

logger = logging.getLogger(__name__)

__all__ = [
    "STATEMENT_TYPES",
    "give_unique_paths",
    "keep_company_lines",
    "keep_lines_of_company",
    "match_column_lines",
    "match_filing_lines",
    "plan_links_of_company",
    "settle_breakdown_links",
    "uncross_lines",
]

STATEMENT_TYPES = ("income", "balancesheet", "cashflow")


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _stored_figures(
    values: Iterable[dict], annual: bool, cash_flow: bool
) -> dict[Any, dict]:
    """``{row_id: {period: value}}``; a cash flow row also gets its year-to-date sums,
    which is how a 10-Q repeats the earlier year."""
    figures: dict[Any, dict] = {}
    for doc in values:
        period = doc.get("reporting_period") or {}
        value, year = _number(doc.get("value")), period.get("fiscal_year")
        quarter = None if annual else period.get("quarter")
        if value is None or year is None or (quarter is None and not annual):
            continue
        row = figures.setdefault(doc.get("concept_id"), {})
        row[(year, quarter)] = value
    if cash_flow and not annual:
        for row in figures.values():
            for year in {y for y, _ in row}:
                for last in (2, 3):
                    parts = [row.get((year, q)) for q in range(1, last + 1)]
                    if all(p is not None for p in parts):
                        row[(year, f"ytd{last}")] = sum(p for p in parts if p)
    return figures


def _filed_figures(
    bundle: StatementBundle, items: list[dict], annual: bool
) -> dict[str, dict]:
    figures: dict[str, dict] = {}
    cash_flow = bundle.statement_type == "cashflow"

    def add(concept: Any, period: tuple, value: Any) -> None:
        number = _number(value)
        if concept and number is not None:
            figures.setdefault(str(concept), {}).setdefault(period, number)

    own = bundle.reporting_period or {}
    year, quarter = own.get("fiscal_year"), None if annual else own.get("quarter")
    if year is not None and (annual or quarter):
        for item in items:
            mark = item.get("sec_html_sign") or item.get("sign_info") or {}
            ytd = cash_flow and quarter in (2, 3) and not mark.get("instant")
            key = (year, f"ytd{quarter}") if ytd else (year, quarter)
            add(item.get("concept"), key, item.get("value"))
    for column in bundle.comparative_periods or []:
        kind = column.get("period_kind")
        period = column.get("reporting_period") or {}
        year, quarter = period.get("fiscal_year"), period.get("quarter")
        if kind == "annual":
            if not annual and bundle.statement_type != "balancesheet":
                continue
            key = (year, None if annual else 4)  # a year-end balance is Q4's
        elif annual or not quarter:
            continue
        else:
            key = (
                (year, quarter) if kind == "quarterly" else (year, f"ytd{int(quarter)}")
            )
        for fact in column.get("concepts") or []:
            add(fact.get("concept"), key, fact.get("value"))
    return figures


def match_filing_lines(
    bundle: StatementBundle, items: list[dict], concepts: Any, values: Any
) -> dict[str, LineMatch]:
    """The stored row of each line in ``items``; empty when the company has no rows yet.

    Grouping headers are ours, not the filer's, and carry no figures: they are left out.
    """
    annual = is_annual_form(bundle.form_type)
    scope = {"cik": bundle.company_cik, "statement_type": bundle.statement_type}
    all_non_dim = list(concepts.find({**scope, "dimension_concept": {"$ne": True}}))
    concept_by_path = {
        str(r["path"]): str(r["concept"])
        for r in all_non_dim
        if r.get("path") and r.get("concept") and not is_polluted_path(r.get("path"))
    }
    rows = [
        row
        for row in all_non_dim
        if not row.get("abstract") and not is_polluted_path(row.get("path"))
    ]
    if not rows:
        return {}
    stored = _stored_figures(
        values.find(
            {**scope, "dimension_value": {"$ne": True}},
            {"concept_id": 1, "value": 1, "reporting_period": 1},
        ),
        annual,
        bundle.statement_type == "cashflow",
    )
    line_concepts = line_concepts_map(
        getattr(concepts, "database", None),
        bundle.company_cik,
        bundle.statement_type,
    )
    filed = _filed_figures(bundle, items, annual)
    matches = match_lines(
        (
            FiledLine(
                concept=str(item["concept"]),
                figures=filed.get(str(item["concept"]), {}),
                label=item.get("label"),
                label_shared=bool(item.get("_label_shared")),
                parent=item.get("parent_concept"),
                part_of=item.get("note_parent"),
            )
            for item in items
            if item.get("concept") and not item.get("abstract")
        ),
        (
            StoredLine(
                row_id=row["_id"],
                concept=str(row.get("concept")),
                figures=stored.get(row["_id"], {}),
                aliases=tuple(row_extra_concepts(row, line_concepts)),
                label=row.get("label"),
                parent=concept_by_path.get(parent_path_of(row.get("path")) or ""),
            )
            for row in rows
        ),
    )
    names = {row["_id"]: row.get("concept") for row in rows}
    for concept, match in matches.items():
        if match.reason == "review":
            logger.warning(
                "line match: %s %s %s is a new row; close to %s (%s)",
                bundle.company_cik,
                bundle.accession_number,
                concept,
                [names.get(i) for i in match.review],
                "check whether they are one line",
            )
        elif match.reason in ("same_figures", "equivalent_tag", "same_label"):
            logger.info(
                "line match: %s %s %s is the row %s (%s)",
                bundle.company_cik,
                bundle.accession_number,
                concept,
                names.get(match.row_id),
                match.reason,
            )
    return matches


def match_column_lines(
    statement: Any,
    accession_number: Optional[str],
    column: dict[str, Any],
    target_form: str,
    concepts: Any,
    values: Any,
    line_ids: dict[str, str],
) -> dict[str, Any]:
    """``{tag: row_id}`` for the lines of one earlier-period column (D-254).

    A 10-Q repeats the last year-end, whose rows are annual ones, and filers move a tag
    from one line to another; so the figures decide here too. Where only the tag speaks,
    the row of the line this filing's own row belongs to (``line_ids``) comes first.
    """
    items = [
        {**item, "concept": str(item["concept"])}
        for item in column.get("concepts") or []
        if item.get("concept")
    ]
    shared = Counter(line_label_key(clean_label(i.get("label"))) for i in items)
    for item in items:
        key = line_label_key(clean_label(item.get("label")))
        item["_label_shared"] = shared[key] > 1
    alone: Any = SimpleNamespace(
        company_cik=statement.company_cik,
        statement_type=statement.statement_type,
        accession_number=accession_number,
        form_type=target_form,
        reporting_period={},
        comparative_periods=[column],
    )
    matches = match_filing_lines(alone, items, concepts, values)
    rows = {
        str(row["line_id"]): row["_id"]
        for row in concepts.find(
            {
                "cik": statement.company_cik,
                "statement_type": statement.statement_type,
                "dimension_concept": {"$ne": True},
                "line_id": {"$in": sorted(set(line_ids.values()))},
            }
        )
    }
    found: dict[str, Any] = {}
    by_figures = {
        concept: match.row_id
        for concept, match in matches.items()
        if match.reason in BY_FIGURES
    }
    for concept, match in matches.items():
        row_id = by_figures.get(concept)
        if row_id is None:
            own = rows.get(line_ids.get(concept, ""))
            row_id = match.row_id if own is None else own
            if row_id in by_figures.values():
                row_id = None  # that row is another line of this filing
        if row_id is not None:
            found[concept] = row_id
    return found


def keep_company_lines(
    repo: CompanyLinesRepo,
    cik: str,
    statement_type: str,
    cadence: str,
    period_end: Optional[str] = None,
    *,
    unified_out: Optional[list[str]] = None,
) -> int:
    """Give every row without a ``line_id`` its line; return how many got one.

    An annual line that a quarterly row joins here is marked ``q4_due``: its Q4 can now be
    calculated, which the company stage does (D-250).
    """
    plan = plan_lines(
        repo.rows(cik, statement_type, cadence),
        repo.lines(cik, statement_type),
        cadence,
        period_end=period_end,
    )
    refused = {
        fields["line_id"]
        for row_id, fields in plan.rows.items()
        if not repo.stamp_row(cadence, row_id, fields)
    }
    # a line whose row could not be written (a frozen company) is not created
    repo.save_lines([ln for i, ln in plan.lines.items() if i not in refused])

    # Unify split annual vs quarterly lines if both cadences later converged onto one tag
    rec = reconcile_cadence_lines(
        repo.rows(cik, statement_type, "annual"),
        repo.rows(cik, statement_type, "quarterly"),
        repo.lines(cik, statement_type),
    )
    if rec.rows:
        try:
            for row_id, fields in rec.rows.items():
                repo.move_row("quarterly", row_id, fields)
                alid = fields.get("line_id")
                if unified_out is not None and alid and alid not in unified_out:
                    unified_out.append(str(alid))
            joined = {str(fields.get("line_id")) for fields in rec.rows.values()}
            repo.save_lines(
                [
                    {**line, "q4_due": True} if lid in joined else line
                    for lid, line in rec.lines.items()
                ]
            )
        except Exception as exc:  # noqa: BLE001 - a frozen company; the ids above stand
            logger.warning(
                "annual and quarterly lines of %s %s not unified: %s",
                cik,
                statement_type,
                exc,
            )
    return len(plan.rows) - len(refused)


def keep_lines_of_company(
    repo: CompanyLinesRepo,
    cik: str,
    *,
    unified_out: Optional[list[str]] = None,
) -> int:
    """``keep_company_lines`` for every statement of a company, annual rows first."""
    return sum(
        keep_company_lines(repo, cik, statement_type, cadence, unified_out=unified_out)
        for cadence in CADENCES
        for statement_type in STATEMENT_TYPES
    )


def uncross_lines(repo: MetricLinesRepo, cik: str) -> int:
    """Give two quarterly rows that carry each other's line their own (D-266); return
    how many rows moved. Their Q4 is calculated again by the company stage."""
    tags: dict[Any, list[str]] = {}
    for cadence in CADENCES:
        for figure in repo.figures(cik, cadence):
            tag = figure.get("reported_concept")
            if tag and figure.get("value") is not None:
                tags.setdefault(figure["concept_id"], []).append(str(tag))

    moved = 0
    for statement_type in STATEMENT_TYPES:
        annual, quarterly = (
            [
                RowTags(r["_id"], str(r["line_id"]), tuple(tags.get(r["_id"], ())))
                for r in repo.rows(cik, statement_type, cadence)
                if r.get("line_id")
                and not r.get("dimension_concept")
                and not r.get("abstract")
            ]
            for cadence in CADENCES
        )
        moves = crossed_lines(annual, quarterly)
        if not moves:
            continue
        for row_id, line_id in moves.items():
            repo.move_row("quarterly", row_id, {"line_id": line_id})
        repo.save_lines(
            [
                {**line, "q4_due": True}
                for line in repo.lines(cik, statement_type)
                if line["line_id"] in moves.values()
            ]
        )
        moved += len(moves)
        logger.info("%s %s: crossed lines put right: %s", cik, statement_type, moves)
    return moved


def give_unique_paths(repo: CompanyLinesRepo, cik: str) -> int:
    """Move apart the rows of a company that share a path (D-240) and bring members back
    under their line (D-315); return how many rows moved."""
    moved = 0
    for cadence in CADENCES:
        for statement_type in STATEMENT_TYPES:
            lost = plan_lost_members(repo.rows(cik, statement_type, cadence))
            for row_id, fields in lost.items():
                repo.move_row(cadence, row_id, fields)
            moved += len(lost)
            plan = plan_unique_paths(repo.rows(cik, statement_type, cadence))
            for row_id, fields in plan.items():
                repo.move_row(cadence, row_id, fields)
            moved += len(plan)
    return moved


def _figures_by_row(values: Iterable[dict]) -> dict[Any, dict]:
    figures: dict[Any, dict] = {}
    for doc in values:
        period = doc.get("reporting_period") or {}
        value = _number(doc.get("value"))
        if value is None or period.get("fiscal_year") is None:
            continue
        # a member's figure may name the line it splits, and its own row beside it
        row_id = doc.get("dimensional_concept_id") or doc.get("concept_id")
        key = (period["fiscal_year"], period.get("quarter"))
        figures.setdefault(row_id, {})[key] = value
    return figures


def plan_links_of_company(repo: MetricLinesRepo, cik: str) -> dict[str, dict]:
    """``{line_id: {breakdown_of, was}}``: the links that name the wrong total (D-345)."""
    figures = {c: _figures_by_row(repo.all_figures(cik, c)) for c in CADENCES}
    plan: dict[str, dict] = {}
    for statement_type in STATEMENT_TYPES:
        lines = repo.lines(cik, statement_type)
        was = {str(line["line_id"]): line.get("breakdown_of") for line in lines}
        rows = {c: repo.rows(cik, statement_type, c) for c in CADENCES}
        for line_id, total in plan_breakdown_links(rows, lines, figures).items():
            plan[line_id] = {"breakdown_of": total, "was": was[line_id]}
    return plan


def settle_breakdown_links(repo: MetricLinesRepo, cik: str) -> dict[str, dict]:
    """Write ``plan_links_of_company``. Needs the final paths of the rows."""
    plan = plan_links_of_company(repo, cik)
    if plan:
        repo.save_lines(
            [
                {"line_id": line_id, "breakdown_of": link["breakdown_of"]}
                for line_id, link in plan.items()
            ]
        )
        logger.info("%s: breakdown links put right: %s", cik, plan)
    return plan
