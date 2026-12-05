"""The canonical reporting period of an earnings release, and its parsers.

Pure: no I/O. Moved out of ``earnings_agents/agent/period.py`` (S3.3), which
re-exports every name, so code that needs the period contract no longer
imports the period agent (and its loop, tools and state).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


class PeriodDetectionError(RuntimeError):
    """The period agent failed or produced an unusable answer."""


@dataclass(frozen=True)
class DetectedPeriod:
    """The one canonical period contract produced by the period agent.

    All reporting-period dimensions, including ``fiscal_year``, come from the
    validated period-agent result.  Downstream code must consume this object
    via :func:`require_detected_period`; it must not reconstruct a period from
    legacy scalar state fields or filing metadata.
    """

    period_type: str
    period_end: date
    quarter: int | None
    period_label: str | None
    fiscal_year: int


_MONTH_NAME_RE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"[.]?\s+(\d{1,2}),?\s+(\d{4})",
    re.IGNORECASE,
)


def parse_period_end_date(period_str: str) -> date | None:
    """Parse a period-agent label date; no period type is inferred here."""
    m = _MONTH_NAME_RE.search(period_str or "")
    if not m:
        return None
    date_str = f"{m.group(1)} {m.group(2)} {m.group(3)}"
    for fmt in ("%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue
    return None


def require_detected_period(state: Any) -> DetectedPeriod:
    """Return the validated, canonical period-agent result from *state*.

    This is the only downstream period contract.  It reads ``detected_period``
    exclusively: no legacy scalar fields, filing dates, fiscal-year-end
    calculations, cadence, or database state can supply or alter the
    reporting period.
    """
    raw = state.get("detected_period")
    if not isinstance(raw, dict):
        raise PeriodDetectionError("period-agent result missing detected_period")

    period_type = raw.get("period_type")
    if period_type not in ("annual", "quarterly"):
        raise PeriodDetectionError(
            "period-agent result missing/invalid detected_period.period_type"
        )

    period_end = parse_detected_period_end(state)
    if period_end is None:
        raise PeriodDetectionError(
            "period-agent result missing/invalid detected_period.period_end"
        )

    quarter = raw.get("quarter")
    if period_type == "annual":
        if quarter is not None:
            raise PeriodDetectionError(
                "period-agent annual result must have detected_period.quarter=null"
            )
    elif quarter not in (1, 2, 3):
        raise PeriodDetectionError(
            "period-agent quarterly result missing/invalid detected_period.quarter"
        )

    fiscal_year = raw.get("fiscal_year")
    if (
        isinstance(fiscal_year, bool)
        or not isinstance(fiscal_year, int)
        or fiscal_year < 1
    ):
        raise PeriodDetectionError(
            "period-agent result missing/invalid detected_period.fiscal_year"
        )

    period_label = raw.get("period_label")
    if period_label is not None and not isinstance(period_label, str):
        raise PeriodDetectionError(
            "period-agent result has invalid detected_period.period_label"
        )

    return DetectedPeriod(
        period_type=period_type,
        period_end=period_end,
        quarter=quarter,
        period_label=period_label,
        fiscal_year=fiscal_year,
    )


def format_period_label(period: DetectedPeriod) -> str:
    """Render the human-readable label for the canonical detected period."""
    if period.quarter is not None:
        return f"FY{period.fiscal_year} Q{period.quarter}"
    return f"FY{period.fiscal_year} (annual)"


def parse_iso_period_end(raw: Any) -> date | None:
    """Parse an ISO ``YYYY-MM-DD`` period-end string into a date.

    Single shared parser for the period agent's normalized period-end string.
    Datetime values from MongoDB are normalized to a plain date; returns
    ``None`` when the value is absent or unparseable.
    """
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except (ValueError, TypeError):
        return None


def parse_detected_period_end(state: Any) -> date | None:
    """Parse the canonical period-agent end date from state.

    The canonical state value is ``detected_period.period_end``.  This helper
    deliberately does not inspect EDGAR metadata or any legacy scalar period
    fields.
    """
    raw = state.get("detected_period")
    if not isinstance(raw, dict):
        return None
    return parse_iso_period_end(raw.get("period_end"))
