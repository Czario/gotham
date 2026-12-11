"""Which name and label a merged row keeps, and what goes to its aliases (D-213).

When two rows are found to be one line (by name, label, alias, stem or the LLM),
the latest filing's concept name and label become the row's own. Every older
concept name moves to ``aliases`` (names only, never labels), so a later filing
using any of them still finds the row. Existing aliases are kept; nothing appears
twice, and the row's own name is never listed as an alias.

Pure rules, no I/O.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Optional

from gotham.domain.concepts.labels import clean_label

__all__ = ["PrimaryName", "is_newer", "merge_names", "period_end"]


def period_end(period: Any) -> Optional[str]:
    """``YYYY-MM-DD`` last day of a fact period (``"a to b"`` or an instant), else None.

    A period written from a parser datetime (``"... 00:00:00"``) ends at the
    exclusive midnight after the last day (FY2022 reads ``2023-01-01 00:00:00``),
    so one day is taken off; a plain ``YYYY-MM-DD`` is already the last day.
    """
    text = str(period or "").strip()
    if not text:
        return None
    end_text = text.rsplit(" to ", 1)[-1].strip()
    try:
        day = date.fromisoformat(end_text[:10])
    except ValueError:
        return None
    if end_text[10:].strip().startswith("00:00:00"):
        day -= timedelta(days=1)
    return day.isoformat()


def is_newer(incoming_end: Optional[str], stored_latest_end: Optional[str]) -> bool:
    """Does the incoming fact end after everything the row already holds?

    Unknown dates count as newer: that is how a row is first written. The same
    period is not newer: when one filing reports a line under two names, the
    stored name stays.
    """
    if not incoming_end or not stored_latest_end:
        return True
    return str(incoming_end)[:10] > str(stored_latest_end)[:10]


class PrimaryName:
    """The outcome of a merge: the row's concept, label and alias list."""

    __slots__ = ("aliases", "concept", "label")

    def __init__(
        self, concept: Optional[str], label: Optional[str], aliases: list[str]
    ):
        self.concept = concept
        self.label = label
        self.aliases = aliases


def merge_names(newest: Mapping[str, Any], *others: Mapping[str, Any]) -> PrimaryName:
    """``newest`` gives the concept and label; every other concept name becomes an alias.

    Each row is ``{"concept", "label", "aliases"}``. The aliases of all rows are
    kept, in order, then the older rows' concept names.
    """
    concept = newest.get("concept") or next(
        (o.get("concept") for o in others if o.get("concept")), None
    )
    label = clean_label(newest.get("label")) or newest.get("label")
    if not label:
        label = next(
            (
                clean_label(o.get("label")) or o.get("label")
                for o in others
                if o.get("label")
            ),
            None,
        )
    pool: list[Any] = []
    for row in (newest, *others):
        pool.extend(row.get("aliases") or [])
    for row in (*others, newest):
        pool.append(row.get("concept"))
    return PrimaryName(concept, label, _unique(pool, concept))


def _unique(names: Iterable[Any], primary: Optional[str]) -> list[str]:
    out: list[str] = []
    for name in names:
        if isinstance(name, str) and name and name != primary and name not in out:
            out.append(name)
    return out
