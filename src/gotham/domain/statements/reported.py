"""What a filing called a figure, and in what unit it gave it (D-237).

A row goes by its newest name. The tag, label and unit a filing used for one figure
are facts about that figure, so they are stored on the value. Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from gotham.domain.concepts.labels import clean_label

__all__ = ["measure", "reported_fields", "reported_name"]

_CURRENCY = re.compile(r"iso4217[:_]?([A-Z]{3})", re.IGNORECASE)
_PLAIN_CURRENCY = re.compile(r"(?<![A-Z])([A-Z]{3})(?![A-Z])")
# unit ids are free text; these are the currencies filers spell without a prefix
_CURRENCIES = frozenset(
    "USD EUR GBP JPY CNY CAD CHF AUD HKD INR KRW TWD BRL MXN SEK NOK DKK SGD ILS ZAR "
    "RUB TRY PLN NZD THB IDR MYR PHP CLP COP PEN ARS RMB".split()
)


def measure(unit: Any) -> dict[str, str]:
    """``{"unit", "currency"}`` of a unit id such as ``iso4217_USD`` or ``usdPerShare``.

    ``unit`` is ``currency``, ``per_share``, ``shares`` or ``pure``. Empty when the id
    says nothing ("Unit1"): a filer may name its units as it likes.
    """
    text = str(unit or "").strip()
    if not text:
        return {}
    found = _CURRENCY.search(text) or _PLAIN_CURRENCY.search(text.upper())
    code = found.group(1).upper() if found else text[:3].upper()
    currency: Optional[str] = code if code in _CURRENCIES else None
    if currency == "RMB":
        currency = "CNY"
    if "share" in text.lower():
        return (
            {"unit": "per_share", "currency": currency}
            if currency
            else {"unit": "shares"}
        )
    if re.search(r"(?:^|[_:])(?:pure|number|percent)$", text, re.IGNORECASE):
        return {"unit": "pure"}
    return {"unit": "currency", "currency": currency} if currency else {}


def reported_name(item: Mapping[str, Any]) -> dict[str, str]:
    """``reported_concept`` and ``reported_label`` of a figure; a name that is not
    known is left out."""
    concept = item.get("source_concept") or item.get("concept")
    label = clean_label(item.get("label"))
    names = {"reported_concept": concept, "reported_label": label}
    return {k: str(v) for k, v in names.items() if v}


def reported_fields(item: Mapping[str, Any]) -> dict[str, str]:
    """The name and the unit of a figure, as fields of its value document."""
    return {**reported_name(item), **measure(item.get("unit"))}
