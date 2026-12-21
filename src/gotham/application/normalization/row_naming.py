"""The one place a row's concept name, label and aliases change in a merge (D-213).

Every way two rows turn out to be one line (reused by name, label, alias, stem or
the LLM; a duplicate row coalesced; a concept promoted; the company merge) ends
here, so the rule cannot drift between paths:

* the newest filing's concept name and label are the row's own;
* every older concept name goes to ``aliases`` (names only, never labels);
* existing aliases stay, nothing repeats, the row's own name is never an alias;
* the kept row answers for the dropped row's line as well (``merged_line_ids``, D-236).

Which side is newest is decided here too, from the periods the rows hold values for.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from gotham.domain.concepts.name_history import merge_histories, record_name
from gotham.domain.concepts.primary_name import merge_names

__all__ = [
    "apply_names",
    "incoming_is_newer",
    "merged_line_ids",
    "name_updates",
    "period_span",
    "row_is_newer",
]


def period_span(values: Any, row_id: Any) -> tuple[Optional[str], Optional[str]]:
    """``(first, last)`` period dates stored for ``row_id``; ``(None, None)`` if none."""
    if values is None or row_id is None:
        return None, None
    try:
        docs = list(values.find({"concept_id": row_id}, {"reporting_period": 1}))
    except (AttributeError, TypeError):  # a store that cannot list values
        return None, None
    ends = []
    for doc in docs:
        rp = doc.get("reporting_period") if isinstance(doc, dict) else None
        if not isinstance(rp, dict):
            continue
        end = rp.get("period_date") or rp.get("end_date")
        if end:
            ends.append(str(end)[:10])
    return (min(ends), max(ends)) if ends else (None, None)


def incoming_is_newer(values: Any, row_id: Any, incoming_end: Optional[str]) -> bool:
    """Does a fact ending ``incoming_end`` come after everything the row holds?

    Unknown dates count as newer (that is how a row is first written); the same
    period is not newer, so when one filing reports a line under two names the
    stored name stays.
    """
    _, last = period_span(values, row_id)
    if not incoming_end or not last:
        return True
    return str(incoming_end)[:10] > last


def row_is_newer(values: Any, row_id: Any, other_id: Any) -> bool:
    """Is ``other_id`` the newer of two stored rows (later last period, then later first)?"""
    first, last = period_span(values, row_id)
    o_first, o_last = period_span(values, other_id)
    return (o_last or "", o_first or "") > (last or "", first or "")


def name_updates(
    stored: Mapping[str, Any],
    other: Mapping[str, Any],
    other_is_newer: bool,
    seen: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """The ``concept`` / ``label`` / ``aliases`` / ``name_history`` fields of ``stored``
    that change when ``other`` is merged into it. Empty when nothing changes.

    ``seen`` (``{"period", "accession", "source"}``) says that ``other``'s name was
    reported for that period by that filing (D-232). Without it the history only
    gains what ``other`` already carries (a merged row's own history)."""
    named = merge_names(other, stored) if other_is_newer else merge_names(stored, other)
    updates: dict[str, Any] = {}
    if named.concept and named.concept != stored.get("concept"):
        updates["concept"] = named.concept
    if named.label and named.label != stored.get("label"):
        updates["label"] = named.label
    if named.aliases != list(stored.get("aliases") or []):
        updates["aliases"] = named.aliases
    history = merge_histories(stored.get("name_history"), other.get("name_history"))
    if seen is not None:
        if not history:  # the name the row had until now, dates unknown
            history = record_name(
                history,
                concept=stored.get("concept"),
                label=stored.get("label"),
                source="seed",
            )
        history = record_name(
            history,
            concept=other.get("concept"),
            label=other.get("label"),
            period=seen.get("period"),
            accession=seen.get("accession"),
            source=str(seen.get("source") or "filing"),
        )
    if history and history != list(stored.get("name_history") or []):
        updates["name_history"] = history
    return updates


def merged_line_ids(stored: Mapping[str, Any], gone: Mapping[str, Any]) -> list[str]:
    """Every line ``stored`` answers for once ``gone`` is merged into it."""
    ids = [
        *(stored.get("merged_line_ids") or []),
        gone.get("line_id"),
        *(gone.get("merged_line_ids") or []),
    ]
    return [i for i in dict.fromkeys(ids) if i and i != stored.get("line_id")]


def apply_names(
    concepts: Any,
    row_id: Any,
    stored: Mapping[str, Any],
    other: Mapping[str, Any],
    other_is_newer: bool,
) -> dict[str, Any]:
    """Write :func:`name_updates` onto the stored row and return what changed.

    ``other`` is a row about to be deleted: whatever points at its line must reach
    the kept row from now on."""
    updates = name_updates(stored, other, other_is_newer)
    lines = merged_line_ids(stored, other)
    if lines != list(stored.get("merged_line_ids") or []):
        updates["merged_line_ids"] = lines
    if updates:
        concepts.update_one({"_id": row_id}, {"$set": updates})
    return updates
