"""Did every breakdown the filing reports get stored? (D-189)

The filing's statement data lists, under each line item, the dimensional facts
(the breakdowns): ``Revenue`` by segment, by country, by product. After a filing is
written, each of them should be a stored row of that line. This compares the two and
names what is missing, so a loss shows up in the load instead of months later.

Pure: callers supply the source items and the stored rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping, Optional

from gotham.domain.concepts.dimension_axes import (
    member_stem,
    only_disclosure_axes,
    same_member,
)
from gotham.domain.concepts.row_identity import WRAPPER_AXES, normalize_axis

__all__ = ["Expected", "Gap", "Stored", "expected_breakdowns", "missing_breakdowns"]

_AGGREGATE_STEMS = frozenset(
    {"operatingsegments", "reportablesegments", "allsegments", "eliminations", "total"}
)


@dataclass(frozen=True)
class Expected:
    statement: str
    parent: str  # local name of the line item
    members: tuple[str, ...]  # the real members of the fact (wrapper axes dropped)
    end: str = ""  # period end, YYYY-MM-DD ("" when the fact has no readable period)
    value: float = 0.0


@dataclass(frozen=True)
class Stored:
    statement: str
    parent: str
    names: tuple[str, ...]  # the row's concept and its aliases
    values: tuple[tuple[str, float], ...] = ()  # (period end YYYY-MM-DD, value)


@dataclass(frozen=True)
class Gap:
    """What is not stored: the whole ``row``, its ``period``, or the ``value``."""

    kind: str
    expected: Expected
    stored_value: Optional[float] = None


def _local(name: Any) -> str:
    return str(name or "").rsplit(":", 1)[-1]


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _period(text: Any) -> tuple[str, Optional[int]]:
    """``(end date, days long)`` from ``"2025-01-01 00:00:00 to 2026-01-01 00:00:00"``
    or an instant; days is None for an instant or an unreadable period."""
    found = _DATE.findall(str(text or ""))
    if not found:
        return "", None
    if len(found) == 1:
        return found[0], None
    try:
        days = (date.fromisoformat(found[-1]) - date.fromisoformat(found[0])).days
    except ValueError:
        days = None
    return found[-1], days


def _near(a: str, b: str) -> bool:
    """Same day, give or take one: the extractor's end of a duration is the next day."""
    try:
        return abs((date.fromisoformat(a) - date.fromisoformat(b)).days) <= 1
    except ValueError:
        return a == b


def _same_value(a: float, b: float) -> bool:
    return abs(abs(a) - abs(b)) <= max(1.0, 1e-3 * max(abs(a), abs(b)))


def _real_members(dimensions: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(m)
        for a, m in dimensions.items()
        if normalize_axis(a) not in WRAPPER_AXES and isinstance(m, str) and m
    )


def expected_breakdowns(
    statements: Iterable[tuple[str, Iterable[Mapping[str, Any]]]],
    *,
    excluded: Optional[Any] = None,
) -> set[Expected]:
    """Breakdowns with a numeric value the filing reports, in storable form.

    *statements*: ``(statement_type, financial_data)`` pairs. *excluded*: callable
    ``fact -> bool`` for facts the loader deliberately drops (forecast, scenario ...).
    Facts on disclosure-only axes and aggregate members are not expected.
    """
    out: set[Expected] = set()
    for statement, items in statements:
        for item in items or []:
            for fact in item.get("dimensional_facts") or []:
                if not isinstance(fact, Mapping) or not isinstance(
                    fact.get("value"), (int, float)
                ):
                    continue
                dims = fact.get("dimensions") or {}
                if not dims or only_disclosure_axes(dims.keys()):
                    continue
                if excluded is not None and excluded(fact):
                    continue
                end, days = _period(fact.get("period"))
                if days is not None and 120 <= days <= 340:
                    continue  # year-to-date: stored as quarters, not as such
                members = _real_members(dims)
                if not members or all(
                    member_stem(m) in _AGGREGATE_STEMS for m in members
                ):
                    continue
                parent = _local(fact.get("concept_name") or item.get("concept"))
                out.add(Expected(statement, parent, members, end, float(fact["value"])))
    return out


def _gap(exp: Expected, stored: Iterable[Stored]) -> Optional[Gap]:
    rows = [
        row
        for row in stored
        if row.statement == exp.statement
        and row.parent == exp.parent
        and any(m == n or same_member(m, n) for m in exp.members for n in row.names)
    ]
    if not rows:
        return Gap("row", exp)
    if not exp.end:
        return None  # no readable period: the row is enough
    at = [v for row in rows for (d, v) in row.values if _near(d, exp.end)]
    if not at:
        return Gap("period", exp)
    if any(_same_value(v, exp.value) for v in at):
        return None
    return Gap("value", exp, at[0])


def missing_breakdowns(
    expected: Iterable[Expected], stored: Iterable[Stored]
) -> list[Gap]:
    """What the filing reports that is not stored: no row, no value for the period,
    or a different value."""
    rows = list(stored)
    gaps = (g for e in expected if (g := _gap(e, rows)) is not None)
    return sorted(
        gaps,
        key=lambda g: (
            g.expected.statement,
            g.expected.parent,
            g.expected.members,
            g.expected.end,
        ),
    )
