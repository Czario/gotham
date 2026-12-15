"""Which dimensional breakdowns belong in a statement (D-186).

A line item such as revenue is reported against many XBRL axes. Only some of them
break the line down (business segment, geography, product or service). Others come
from a disclosure note that happens to use the same fact: concentration risk
(``GeographicConcentrationRiskMember`` carries the whole revenue), related party
transactions (a ``ChiefExecutiveOfficerMember`` under Sales & Marketing), other
commitments. Storing them puts rows in the statement that are not part of it.

Also: two filings may name one segment differently
(``CommercialMember`` and ``CommercialOperatingSegmentMember``). ``member_stem``
gives the part that carries the meaning so such rows can be recognised as one.

Pure rules, no I/O.
"""

from __future__ import annotations

import re
from typing import Any

from gotham.domain.concepts.row_identity import (
    WRAPPER_AXES,
    member_owner,
    normalize_axis,
)

__all__ = [
    "DISCLOSURE_AXES",
    "is_disclosure_axis",
    "only_disclosure_axes",
    "member_stem",
    "real_axes",
    "same_member",
]

# normalize_axis() tokens of axes that are disclosure schedules, never a statement
# breakdown. Extend with evidence from real filings (each one is a test).
DISCLOSURE_AXES: frozenset[str] = frozenset(
    {
        "concentrationriskbytype",
        "relatedpartytransactionsbyrelatedparty",
        "othercommitments",
    }
)


def is_disclosure_axis(axis: Any) -> bool:
    """True when *axis* (prefixed or bare, with or without ``Axis``) is a disclosure axis."""
    return normalize_axis(axis) in DISCLOSURE_AXES


def only_disclosure_axes(axes: Any) -> bool:
    """True when every real axis of a fact is a disclosure axis.

    A disclosure axis next to a real breakdown is only a companion: US revenue
    can be on ``StatementGeographicalAxis`` *and* ``ConcentrationRiskByTypeAxis`` and
    must stay. Wrapper axes (consolidation items, ...) do not count.
    """
    real = [a for a in axes if normalize_axis(a) not in WRAPPER_AXES]
    return bool(real) and all(is_disclosure_axis(a) for a in real)


# words dropped from a member name before comparing: they say what kind of member
# it is, not which one
_NOISE = ("operatingsegment", "reportablesegment", "segment", "member")


def member_stem(member: Any) -> str:
    """The meaningful part of a member name, lower case, namespace dropped.

    ``x:CommercialOperatingSegmentMember`` and ``x:CommercialMember`` both give
    ``commercial``. A member that is nothing but noise keeps its whole name, so
    ``OperatingSegmentsMember`` is never reduced to an empty stem.
    """
    local = str(member or "").rsplit(":", 1)[-1]
    text = re.sub(r"[^a-z0-9]", "", local.lower())
    stem = text
    changed = True
    while changed:  # "OperatingSegmentMember": segment, then operating, then member
        changed = False
        for word in _NOISE:
            if stem.endswith(word) and len(stem) > len(word):
                stem = stem[: -len(word)]
                changed = True
    return stem if stem else text


def same_member(a: Any, b: Any) -> bool:
    """True when two members of one company mean the same thing.

    Same namespace (or one without), and the same stem. ``us-gaap:GovernmentMember``
    and ``x:GovernmentMember`` stay apart: a different owner is a different member.
    Two prefixes of the filer's own are one owner: the filer was renamed (D-217).
    """
    pa, pb = member_owner(a), member_owner(b)
    if pa and pb and pa != pb:
        return False
    sa, sb = member_stem(a), member_stem(b)
    return bool(sa) and sa == sb


def real_axes(dimensions: Any) -> dict[str, str]:
    """``{axis: member}`` of a fact without its wrapper axes (consolidation items ...).

    Wrapper axes only say which statement or segment container a fact sits in; the
    breakdown is on the other axes, whatever they are called.
    """
    if not isinstance(dimensions, dict):
        return {}
    return {
        a: m
        for a, m in dimensions.items()
        if normalize_axis(a) not in WRAPPER_AXES and isinstance(m, str) and m
    }
