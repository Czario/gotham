"""One sign convention per income statement line (D-218).

A value is stored with the sign the filing prints (D-170). Filings of one company do
not always print a line the same way: "(Provision for) benefit from income taxes"
shows a charge in brackets, "Provision for income taxes" shows it plain. Stored side
by side, the same kind of quarter is minus in one column and plus in the next.

Every value says whether it is printed *reversed*, the opposite of its XBRL sign. The
newest value that says so sets the convention of its line; the others follow it. A
value that does not say (older rows, derived values) is never changed, nor is one read
from another XBRL tag: "reversed" compares with the tag's own sign, and an income tag
and an expense tag joined on one line have opposite ones.

Pure rules, no I/O.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

__all__ = [
    "aligned_fields",
    "as_printed",
    "in_stored_sign",
    "is_reversed",
    "known_in_stored_sign",
    "mark_for_value",
    "printed_sign_stands",
    "values_to_flip",
]

_MARKS = ("sec_html_sign", "sign_info", "sec_verification")


def is_reversed(doc: Mapping[str, Any]) -> Optional[bool]:
    """Does the stored value carry the opposite of its XBRL sign? None when unknown."""
    if doc.get("calculated") or doc.get("derived"):
        return None
    sign = doc.get("sec_html_sign")
    # "sec_verification" is how rows stored before D-224 carry it
    marker = doc.get("sign_info") or doc.get("sec_verification")
    if isinstance(sign, Mapping) and sign:
        if not isinstance(sign.get("reversed"), bool):
            return None
        return sign["reversed"] != bool(sign.get("aligned"))
    if isinstance(marker, Mapping):
        printed_reversed = marker.get("sign_from") == "xbrl_negated_label" or bool(
            marker.get("reversed")
        )
        return printed_reversed != bool(marker.get("aligned"))
    return None


def _tag(doc: Mapping[str, Any]) -> str:
    sign = doc.get("sec_html_sign")
    return str(sign.get("concept") or "") if isinstance(sign, Mapping) else ""


def _when(doc: Mapping[str, Any]) -> str:
    period = doc.get("reporting_period") or {}
    return str(period.get("period_date") or period.get("end_date") or "")[:10]


def values_to_flip(docs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The values of one line that do not follow its newest known convention."""
    known = [(d, is_reversed(d)) for d in docs]
    known = [(d, r) for d, r in known if r is not None and d.get("value")]
    if not known:
        return []
    newest, convention = max(known, key=lambda pair: _when(pair[0]))
    tag = _tag(newest)
    return [
        d
        for d, r in known
        if r != convention and (not tag or not _tag(d) or _tag(d) == tag)
    ]


def aligned_fields(doc: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of ``doc`` with the other sign; the mark records the change, so the
    printed sign can always be told from the stored one."""

    def flipped(part: Mapping[str, Any]) -> dict[str, Any]:
        value = part.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return {**part, "value": -value}
        return dict(part)

    fields: dict[str, Any] = {"value": -doc["value"]}
    if isinstance(doc.get("as_reported"), Mapping):
        fields["as_reported"] = flipped(doc["as_reported"])
    if isinstance(doc.get("revisions"), list):
        fields["revisions"] = [
            flipped(r) if isinstance(r, Mapping) else r for r in doc["revisions"]
        ]
    info = doc.get("revised_info")
    if isinstance(info, Mapping):
        fields["revised_info"] = {
            **info,
            **{
                k: -info[k]
                for k in ("previous_value", "delta")
                if isinstance(info.get(k), (int, float))
            },
        }
    for mark in _MARKS:
        evidence = doc.get(mark)
        if isinstance(evidence, Mapping) and evidence:
            fields[mark] = {**evidence, "aligned": not evidence.get("aligned")}
            break
    return fields


def as_printed(doc: Mapping[str, Any]) -> dict[str, Any]:
    """The stored value with the sign its filing prints, undoing an alignment. A filing
    loaded again is compared with this, not with the aligned figure."""
    if any(isinstance(doc.get(m), Mapping) and doc[m].get("aligned") for m in _MARKS):
        return {**doc, **aligned_fields(doc)}
    return dict(doc)


def printed_sign_stands(statement_type: Any, incoming: Mapping[str, Any]) -> bool:
    """Is the sign of ``incoming`` the direction of the money (D-321)?

    On a cash flow statement brackets mean money going out, in every filing. A filer that
    turned the sign of its XBRL and prints the same as before did not turn the figure.
    Only a sign read from the page counts, not one taken from the XBRL labels.
    """
    if statement_type != "cashflow":
        return False
    info = incoming.get("sign_info")
    return bool(incoming.get("sec_html_sign")) or (
        isinstance(info, Mapping) and info.get("sign_from") == "filing_page"
    )


def in_stored_sign(
    stored: Mapping[str, Any], incoming: Mapping[str, Any], value: float
) -> float:
    """The printed ``value`` of ``incoming`` in the sign convention of ``stored``.

    It is turned only when both say how they were printed and they differ. Otherwise
    the sign is part of the figure: a profit restated as a loss stays a loss.
    """
    ours, theirs = is_reversed(stored), is_reversed(incoming)
    if ours is None or theirs is None or ours == theirs:
        return value
    tag, other = _tag(stored), _tag(incoming)
    return -value if not tag or not other or tag == other else value


def known_in_stored_sign(
    stored: Sequence[Mapping[str, Any]], incoming: Mapping[str, Any], value: float
) -> Optional[float]:
    """``value`` in the sign of the ``stored`` figures of its line when both say how
    they were printed, else None. A first quarter counts: a year-to-date figure of
    three months is stored as filed, only marked as calculated."""

    def evidence(doc: Mapping[str, Any]) -> dict[str, Any]:
        return {m: doc[m] for m in _MARKS if doc.get(m)}

    theirs = evidence(incoming)
    if is_reversed(theirs) is None:
        return None
    for doc in stored:
        ours = evidence(doc)
        if is_reversed(ours) is None or (
            _tag(ours) and _tag(theirs) and _tag(ours) != _tag(theirs)
        ):
            continue
        return in_stored_sign(ours, theirs, value)
    return None


def mark_for_value(
    mark: Mapping[str, Any], printed: float, stored: float
) -> dict[str, Any]:
    """The evidence to store with ``stored`` when the filing prints ``printed``: a
    comparative column can be turned to the stored convention, and the mark says so."""
    if printed * stored < 0:
        return {**mark, "aligned": not mark.get("aligned")}
    return dict(mark)
