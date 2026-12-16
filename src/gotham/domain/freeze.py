"""Which stored financial data an admin has frozen.

The admin backend writes one ``freeze_states`` document per active freeze. A
stock freeze lists the periods that existed when it was made (``periods``):
periods added later stay editable. Older stock freezes have no list and protect
everything.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from gotham.domain.statements.statement_type import canonical_statement_type

_ALIASES = {"cash_flows": "cashflow", "cashflow_statement": "cashflow"}


def _statement(raw: Any) -> str:
    name = canonical_statement_type(raw)
    return _ALIASES.get(name, name)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _covers(
    scope: Mapping[str, Any],
    statement: str,
    period_type: str,
    fiscal_year: int | None,
    quarter: int | None,
) -> bool:
    """Does a freeze scope without a period list cover this period?"""
    level = scope.get("level")
    if level == "stock":
        return True
    if level == "statement":
        return scope.get("statementType") == statement
    if level == "period":
        if (
            scope.get("statementType") != statement
            or scope.get("periodType") != period_type
        ):
            return False
        if fiscal_year is None:
            return True
        return scope.get("fiscalYear") == fiscal_year and (
            period_type == "annually" or scope.get("quarter") == quarter
        )
    if level == "selection":
        if statement not in (scope.get("statementTypes") or []):
            return False
        if scope.get("periodType") not in (None, period_type):
            return False
        years = scope.get("fiscalYears")
        if years and fiscal_year is not None and fiscal_year not in years:
            return False
        quarters = scope.get("quarters")
        return not quarters or fiscal_year is None or quarter in quarters
    return True  # an unknown level protects rather than exposes


def period_is_frozen(
    states: Iterable[Mapping[str, Any]],
    *,
    statement_type: Any,
    period_type: str,
    fiscal_year: int | None,
    quarter: int | None,
) -> bool:
    """Is this statement period frozen? ``period_type``: annually | quarterly.

    A period that cannot be identified (no fiscal year, or a quarterly one
    without a quarter) counts as frozen if any period it could be is.
    """
    statement = _statement(statement_type)
    if period_type == "quarterly" and quarter is None:
        fiscal_year = None
    if period_type == "annually":
        quarter = None
    for state in states:
        snapshot = state.get("periods")
        if snapshot is None:
            if _covers(state["scope"], statement, period_type, fiscal_year, quarter):
                return True
        elif any(
            p.get("statementType") == statement
            and p.get("periodType") == period_type
            and (
                fiscal_year is None
                or (p.get("fiscalYear") == fiscal_year and p.get("quarter") == quarter)
            )
            for p in snapshot
        ):
            return True
    return False


def written_before_freeze(
    states: Iterable[Mapping[str, Any]], written_at: datetime | None
) -> bool:
    """Was a record written before a stock snapshot freeze that is still active?"""
    if written_at is None:
        return False
    moment = _naive_utc(written_at)
    return any(
        s.get("periods") is not None and moment <= _naive_utc(s["createdAt"])
        for s in states
    )


def row_is_frozen(
    states: Iterable[Mapping[str, Any]],
    *,
    statement_type: Any,
    period_type: str,
    written_at: datetime | None,
) -> bool:
    """Is a hierarchy row frozen? Rows added after a stock freeze are not."""
    statement = _statement(statement_type)
    for state in states:
        snapshot = state.get("periods")
        if snapshot is not None:
            if written_before_freeze([state], written_at) and any(
                p.get("statementType") == statement
                and p.get("periodType") == period_type
                for p in snapshot
            ):
                return True
        elif _covers(state["scope"], statement, period_type, None, None):
            return True
    return False


__all__ = ["period_is_frozen", "row_is_frozen", "written_before_freeze"]
