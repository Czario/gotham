"""What was known of a stored figure on the day a filing was made (D-333). Pure: no I/O.

A filing gives the year to date, and a quarter is that less the quarters before, as they
were then. A filing of the year after may have restated or merged one of those quarters.
When the older filing is read again, its year to date still stands on the old figures.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

__all__ = ["first_figure_again", "given_again_after", "known_on"]


def _day(doc: Any) -> str:
    return str((doc or {}).get("filing_date") or "")[:10]


def given_again_after(doc: Mapping[str, Any], day: Optional[str]) -> bool:
    """A filing made after ``day`` gave this figure another time, or merged it away."""
    if not day:
        return False
    later = [*(doc.get("revisions") or []), doc.get("merged_away") or {}]
    return any(_day(given) > str(day)[:10] for given in later)


def known_on(doc: Mapping[str, Any], day: Optional[str]) -> Optional[float]:
    """The figure of ``doc`` on ``day``: what the filings up to then gave."""
    now = doc.get("value")
    if not given_again_after(doc, day):
        return now
    first = doc.get("as_reported") or {}
    given = [first, *(doc.get("revisions") or [])]
    then = [
        g["value"]
        for g in given
        if isinstance(g.get("value"), (int, float)) and _day(g) <= str(day)[:10]
    ]
    return then[-1] if then else now


def first_figure_again(
    doc: Mapping[str, Any], accession: str, value: Optional[float]
) -> dict[str, Any]:
    """The fields to set when the filing that gave ``doc`` first is read again and its
    figure is now another one (D-342): the figure of today stays as it is."""
    first = doc.get("as_reported") or {}
    if (
        value is None
        or not accession
        or first.get("accession_number") != accession
        or not isinstance(first.get("value"), (int, float))
        or abs(first["value"] - value) <= max(abs(value) * 1e-6, 1.0)
    ):
        return {}
    fields: dict[str, Any] = {"as_reported": {**first, "value": value}}
    if doc.get("revisions"):
        fields["revisions"] = [
            {**given, "value": value}
            if given.get("role") == "original_primary"
            and given.get("accession_number") == accession
            else given
            for given in doc["revisions"]
        ]
    return fields
