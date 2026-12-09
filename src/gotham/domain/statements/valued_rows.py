"""Which statement rows are written (D-171).

A row is written only when it carries a value. The one exception is a grouping
header: a ``custom:`` heading the agents create, or any row that is the parent
of a written row (it groups them). A line item the filing shows with no value
in any period has nothing to store, so it gets no concept either.
"""

from __future__ import annotations

from typing import Any, Iterable


def _has_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valued(item: dict[str, Any]) -> bool:
    if _has_number(item.get("value")):
        return True
    for fact in item.get("dimensional_facts") or []:
        if isinstance(fact, dict) and _has_number(fact.get("value")):
            return True
    return False


def _comparative_concepts(periods: Iterable[Any]) -> set[str]:
    """Concepts that have a value in a comparative period."""
    found: set[str] = set()
    for period in periods or []:
        if not isinstance(period, dict):
            continue
        for entry in period.get("concepts") or []:
            if isinstance(entry, dict) and _has_number(entry.get("value")):
                found.add(str(entry.get("concept") or ""))
        for entry in period.get("dimensional_facts") or []:
            if not isinstance(entry, dict):
                continue
            data = entry.get("dimension_data")
            if isinstance(data, dict) and _has_number(data.get("value")):
                found.add(
                    str(entry.get("parent_concept") or entry.get("concept") or "")
                )
    return found


def is_grouping_header(item: dict[str, Any]) -> bool:
    """A ``custom:`` heading that groups other rows (never carries a value)."""
    concept = str(item.get("concept") or "")
    return concept.startswith("custom:") and (
        bool(item.get("abstract")) or concept.endswith("Segmentation")
    )


def rows_to_write(
    items: list[dict[str, Any]], comparative_periods: Iterable[Any] = ()
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split *items* into the rows to write and the concepts left out.

    Kept: a row with a value (its own, a breakdown's, or a comparative
    period's), a ``custom:`` grouping header, and every parent of a kept row.
    """
    with_comparative = _comparative_concepts(comparative_periods)
    by_concept = {str(i.get("concept") or ""): i for i in items if isinstance(i, dict)}
    keep: set[str] = set()
    for concept, item in by_concept.items():
        if _valued(item) or concept in with_comparative or is_grouping_header(item):
            keep.add(concept)
    # a parent of a kept row groups it: keep the chain up to the top
    for concept in list(keep):
        parent = by_concept.get(concept, {}).get("parent_concept")
        seen: set[str] = set()
        while parent and parent in by_concept and parent not in seen:
            seen.add(parent)
            keep.add(parent)
            parent = by_concept[parent].get("parent_concept")
    kept = [i for i in items if str(i.get("concept") or "") in keep]
    dropped = [c for c in by_concept if c not in keep]
    return kept, dropped
