"""Which concept name a row was reported under, and in which filings (D-232).

A row keeps ``name_history``: one entry per concept name it has been reported
under::

    {"concept": "us-gaap:SalesRevenueNet", "label": "Net sales",
     "first_period": "2014-12-31", "last_period": "2017-12-31",
     "first_accession": "0001-15-000001", "last_accession": "0001-18-000002",
     "source": "filing"}

``first_*`` / ``last_*`` are the earliest and latest period the name was seen for,
and the accession of the filing that reported them (a tie keeps the filing seen
first, so an original filing is not replaced by a later one repeating the period).
``source`` says where the entry came from: ``filing`` (a load or ``--fill-aliases``),
``merge`` (an admin merge) or ``seed`` (the stored name, dates unknown).

Pure rules, no I/O.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional

__all__ = ["merge_histories", "record_name"]

_SOURCE_RANK = {"filing": 0, "merge": 1, "seed": 2}


def _day(value: Any) -> Optional[str]:
    text = str(value or "")[:10]
    return text or None


def _extend(entry: dict[str, Any], other: Mapping[str, Any]) -> bool:
    """Stretch ``entry`` to cover ``other``'s periods; True when anything changed."""
    changed = False
    first = _day(other.get("first_period"))
    last = _day(other.get("last_period"))
    if first and (not entry.get("first_period") or first < entry["first_period"]):
        entry["first_period"] = first
        entry["first_accession"] = other.get("first_accession")
        changed = True
    elif (
        first
        and first == entry.get("first_period")
        and not entry.get("first_accession")
    ):
        if other.get("first_accession"):
            entry["first_accession"] = other["first_accession"]
            changed = True
    if last and (not entry.get("last_period") or last > entry["last_period"]):
        entry["last_period"] = last
        entry["last_accession"] = other.get("last_accession")
        changed = True
    elif last and last == entry.get("last_period") and not entry.get("last_accession"):
        if other.get("last_accession"):
            entry["last_accession"] = other["last_accession"]
            changed = True
    label = other.get("label")
    if label and not entry.get("label"):
        entry["label"] = label
        changed = True
    # a dated, filed source replaces a placeholder (seed) source
    src, new = entry.get("source"), other.get("source")
    if new and _SOURCE_RANK.get(new, 3) < _SOURCE_RANK.get(src or "seed", 3):
        entry["source"] = new
        changed = True
    return changed


def _order(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda e: (e.get("first_period") or "", e["concept"]))


def merge_histories(*histories: Optional[Iterable[Mapping[str, Any]]]) -> list[dict]:
    """The union of several histories: one entry per concept name, periods widened."""
    by_name: dict[str, dict[str, Any]] = {}
    for history in histories:
        for item in history or []:
            name = item.get("concept")
            if not name:
                continue
            if name not in by_name:
                by_name[name] = {"concept": name, "source": item.get("source")}
                by_name[name].update(
                    {
                        k: item.get(k)
                        for k in (
                            "label",
                            "first_period",
                            "last_period",
                            "first_accession",
                            "last_accession",
                        )
                    }
                )
                by_name[name]["first_period"] = _day(by_name[name]["first_period"])
                by_name[name]["last_period"] = _day(by_name[name]["last_period"])
            else:
                _extend(by_name[name], item)
    return _order(by_name.values())


def record_name(
    history: Optional[Iterable[Mapping[str, Any]]],
    *,
    concept: Optional[str],
    label: Optional[str] = None,
    period: Optional[str] = None,
    accession: Optional[str] = None,
    source: str = "filing",
) -> list[dict]:
    """``history`` with one sighting added: ``concept`` was reported for ``period``
    by filing ``accession``."""
    if not concept:
        return merge_histories(history)
    sighting = {
        "concept": concept,
        "label": label,
        "first_period": period,
        "last_period": period,
        "first_accession": accession,
        "last_accession": accession,
        "source": source,
    }
    return merge_histories(history, [sighting])
