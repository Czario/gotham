"""Keep the share figures of a company on the share basis of today (D-344).

Runs after every load, and on its own when the price service found a new split. The rules
are in ``domain/statements/stock_splits``. The filed ``value`` is never changed: line
matching, revisions and the ratio engine read it. What the pages show goes beside it, in
``split_adjusted``.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

from gotham.application.normalization.runtime import StockSplitsRepo
from gotham.domain.concepts.company_line import CADENCES
from gotham.domain.statements.concept_kind import eps_inputs
from gotham.domain.statements.stock_splits import (
    Period,
    ShareFigure,
    Split,
    adjust_for_splits,
    check_splits,
    share_line,
)

__all__ = ["SplitPlan", "adjust_company_for_splits", "plan_company_splits"]

FIELD = "split_adjusted"
#: net income tags, the best one first
_PROFITS: tuple[str, ...] = tuple(
    dict.fromkeys(
        tag
        for eps in ("EarningsPerShareBasic", "EarningsPerShareDiluted")
        for tag in (eps_inputs(eps) or ((), ()))[0]
    )
) + ("ProfitLoss",)


@dataclass(frozen=True)
class SplitFigure:
    """One share figure of the plan, for a report."""

    cadence: str
    value_id: Any
    tag: str
    label: str
    part: bool
    year: int
    quarter: int
    value: float
    record: Optional[dict[str, Any]]
    changed: bool


@dataclass
class SplitPlan:
    splits: tuple[Split, ...] = ()
    #: named by the price source, but the share counts show no split
    not_seen: tuple[Split, ...] = ()
    figures: list[SplitFigure] = field(default_factory=list)

    def counts(self) -> Counter[str]:
        found = Counter(str(f.record["status"]) for f in self.figures if f.record)
        found["changed"] = sum(f.changed for f in self.figures)
        found["splits"] = len(self.splits)
        found["not_seen"] = len(self.not_seen)
        return found


def _local(tag: Any) -> str:
    return str(tag or "").split(":")[-1]


def _tag(row: dict) -> str:
    """A breakdown row is named after its member; the line it belongs to counts."""
    return _local(
        row.get("concept_name") if row.get("dimension_concept") else row.get("concept")
    )


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value))
    except ValueError:
        return None


def _day(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _period(doc: dict, cadence: str) -> Optional[Period]:
    period = doc.get("reporting_period") or {}
    end = _day(period.get("end_date") or period.get("period_date"))
    year = period.get("fiscal_year")
    quarter = period.get("quarter") if cadence == "quarterly" else 0
    if end is None or year is None or quarter is None:
        return None
    return Period(cadence, int(year), int(quarter), end)


def _filing(doc: dict) -> tuple[str, Optional[date], Optional[int]]:
    """``(accession number, day, year)`` of the filing the value was read from."""
    revised = doc.get("revised_info") or {}
    number = revised.get("revised_by_accession")
    if number:
        day = _day(revised.get("revised_filing_date"))
    else:
        number = doc.get("accession_number")
        day = _day(doc.get("filing_date"))
    parts = str(number or "").split("-")
    known = len(parts) == 3 and len(parts[0]) == 10 and len(parts[1]) == 2
    year = 2000 + int(parts[1]) if known and parts[1].isdigit() else None
    if day is not None and year is not None and day.year != year:
        day = None  # not the day of this filing
    return str(number or ""), day, year


def plan_company_splits(repo: StockSplitsRepo, cik: str) -> SplitPlan:
    """What ``adjust_company_for_splits`` would write; reads only."""
    plan = SplitPlan()
    figures: list[ShareFigure] = []
    profits: dict[Period, tuple[int, float]] = {}
    read: list[tuple[str, dict, dict, float, Period]] = []
    for cadence in CADENCES:
        rows = {}
        for row in repo.share_rows(cik, cadence):
            is_profit = _tag(row) in _PROFITS and not row.get("dimension_concept")
            if is_profit or share_line(_tag(row), str(row.get("statement_type"))):
                rows[row["_id"]] = row
        if not rows:
            continue
        for doc in repo.values(cik, cadence, list(rows)):
            row = rows.get(doc.get("dimensional_concept_id")) or rows.get(
                doc.get("concept_id")
            )
            value, period = _number(doc.get("value")), _period(doc, cadence)
            if row is None or value is None or period is None:
                continue
            tag = _tag(row)
            kind = share_line(tag, str(row.get("statement_type")))
            if kind is None:
                rank = _PROFITS.index(tag)
                if value and (period not in profits or rank < profits[period][0]):
                    profits[period] = (rank, value)
                continue
            number, day, year = _filing(doc)
            read.append((cadence, doc, row, value, period))
            figures.append(
                ShareFigure(
                    key=(cadence, doc["_id"]),
                    line=str(row.get("line_id") or tag),
                    kind=kind,
                    period=period,
                    value=value,
                    filing=number,
                    filed_on=day,
                    filed_year=year,
                    calculated=bool(doc.get("calculated"))
                    or doc.get("source") == "auto_q4_from_annual",
                    part=bool(row.get("dimension_concept")),
                    diluted="Dilut" in tag,
                )
            )
    amounts = {period: value for period, (_, value) in profits.items()}
    named = repo.splits(cik)
    plan.splits = check_splits(figures, named, amounts)
    plan.not_seen = tuple(split for split in named if split not in plan.splits)
    found = adjust_for_splits(figures, plan.splits, amounts)
    for cadence, doc, row, value, period in read:
        adjusted = found.get((cadence, doc["_id"]))
        record = adjusted.as_record() if adjusted else None
        plan.figures.append(
            SplitFigure(
                cadence=cadence,
                value_id=doc["_id"],
                tag=_tag(row),
                label=str(row.get("label") or ""),
                part=bool(row.get("dimension_concept")),
                year=period.year,
                quarter=period.quarter,
                value=value,
                record=record,
                changed=record != doc.get(FIELD),
            )
        )
    return plan


def adjust_company_for_splits(repo: StockSplitsRepo, cik: str) -> SplitPlan:
    """Write what changed. Running it again writes nothing."""
    plan = plan_company_splits(repo, cik)
    for cadence in CADENCES:
        changed = {
            f.value_id: f.record
            for f in plan.figures
            if f.changed and f.cadence == cadence
        }
        if changed:
            repo.save(cadence, changed, cik=cik)
    repo.save_company_splits(
        cik,
        [
            split.as_record() | {"in_figures": split in plan.splits}
            for split in sorted((*plan.splits, *plan.not_seen), key=lambda s: s.date)
        ],
    )
    return plan
