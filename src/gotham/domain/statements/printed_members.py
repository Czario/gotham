"""The amount of a line that a statement prints only by member (D-289).

Restricted cash can be printed as two lines, one in prepaid expenses and one in other
assets, both with one tag and no fact for the whole. The amount of the tag on that page is
the sum of the members printed there. The first member alone is not the line.

Pure rule, no I/O.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Hashable, Iterable, Mapping, NamedTuple, Optional

__all__ = ["MemberFact", "PrintedSum", "sums_of_printed_members"]

#: axes whose members are other entities or other versions of a figure, not parts of it
_NOT_PARTS = (
    "LegalEntityAxis",
    "ConsolidatedEntitiesAxis",
    "StatementScenarioAxis",
    "RestatementAxis",
    "ErrorCorrectionAxis",
)


class MemberFact(NamedTuple):
    period: Hashable
    #: ``{axis: member}`` of the fact
    members: Mapping[str, str]
    value: float
    source: Any = None


class PrintedSum(NamedTuple):
    value: float
    facts: tuple[MemberFact, ...]


def sums_of_printed_members(
    facts: Iterable[MemberFact], printed: Mapping[str, Mapping[str, Optional[str]]]
) -> dict[Hashable, PrintedSum]:
    """``{period: sum}`` of the facts whose one member is printed on the statement.

    ``printed`` is ``{axis: {member: the printed member it is under, or None}}``. A member
    under another one that has a figure of its own is already in that figure. The facts of
    a tag must all be on one printed axis: two axes are two ways to split one amount.
    """
    by_axis: dict[str, dict[Hashable, dict[str, MemberFact]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    for fact in facts:
        if len(fact.members) != 1:
            continue
        ((axis, member),) = fact.members.items()
        if axis.endswith(_NOT_PARTS) or member not in printed.get(axis, {}):
            continue
        by_axis[axis][fact.period].setdefault(member, fact)
    if len(by_axis) != 1:
        return {}
    ((axis, periods),) = by_axis.items()
    sums: dict[Hashable, PrintedSum] = {}
    for period, found in periods.items():
        parts = []
        for member, fact in found.items():
            above = printed[axis][member]
            while above is not None and above not in found:
                above = printed[axis].get(above)
            if above is None:
                parts.append(fact)
        sums[period] = PrintedSum(sum(p.value for p in parts), tuple(parts))
    return sums
