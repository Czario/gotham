"""The fiscal year a filing states about itself, checked against its neighbours.

A filer types the year by hand (``DocumentFiscalYearFocus``) and sometimes
leaves last year's in. The date alone cannot tell, because companies name their
years differently. The company's own filings can: the same quarter one year
earlier or later must carry the year before or after.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Optional

_YEAR_DAYS = 365.25
_SLACK_DAYS = 20
_NEIGHBOUR_YEARS = 4
_VOTES_NEEDED = 3


@dataclass(frozen=True)
class StatedPeriod:
    """What one filing says about itself, and the date its figures end."""

    accession: str
    fiscal_year: int
    fiscal_period: str
    end: date


def corrected_fiscal_year(
    filing: StatedPeriod, others: Iterable[StatedPeriod]
) -> Optional[int]:
    """The year the filing should have stated, or ``None`` to keep its own.

    It is corrected only when another filing states the same year and quarter
    for another period, and three of every four of the same quarters within four
    years (three at least) agree on another year. Two were not enough: a second
    mistake beside the first one outvoted the right year.
    """
    votes: dict[int, int] = {}
    taken = False
    for other in others:
        if (
            other.accession == filing.accession
            or other.fiscal_period != filing.fiscal_period
        ):
            continue
        days = (filing.end - other.end).days
        years = round(days / _YEAR_DAYS)
        if not 1 <= abs(years) <= _NEIGHBOUR_YEARS:
            continue
        if abs(days - years * _YEAR_DAYS) > _SLACK_DAYS:
            continue
        taken = taken or other.fiscal_year == filing.fiscal_year
        year = other.fiscal_year + years
        votes[year] = votes.get(year, 0) + 1
    if not taken:
        return None
    year, count = max(votes.items(), key=lambda item: item[1])
    clear = count >= _VOTES_NEEDED and 4 * count >= 3 * sum(votes.values())
    if year == filing.fiscal_year or not clear:
        return None
    return year


def stated_periods(company_facts: dict[str, Any]) -> list[StatedPeriod]:
    """What each 10-K and 10-Q of the company states, from SEC's company facts."""
    found: dict[str, StatedPeriod] = {}
    for concept in (company_facts.get("facts") or {}).get("us-gaap", {}).values():
        for facts in (concept.get("units") or {}).values():
            for fact in facts:
                if fact.get("form") not in ("10-K", "10-Q") or not fact.get("start"):
                    continue
                accession, year = fact.get("accn"), fact.get("fy")
                period = fact.get("fp")
                if not (accession and year and period and fact.get("end")):
                    continue
                end = date.fromisoformat(fact["end"])
                known = found.get(accession)
                if known is None or end > known.end:
                    found[accession] = StatedPeriod(accession, int(year), period, end)
    return list(found.values())
