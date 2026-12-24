"""Which stored quarters belong to an annual figure, for Q4 = year - quarters (D-257).

An annual row and its quarterly row share a line, but filers move tags between lines, so
in some years the linked row holds another line's quarters, or none while the quarters
stand in another row. The tag each figure was reported under in that year settles it.
Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Optional

from gotham.domain.concepts.line_match import tag_key

__all__ = ["AnnualLine", "Pairing", "QuarterRow", "group_changed", "pair_quarters"]

QUARTERS = (1, 2, 3)


@dataclass(frozen=True)
class AnnualLine:
    """An annual figure: the tag and label it goes by this year, and its linked row."""

    tag: str
    linked: Any = None
    label: str = ""


@dataclass(frozen=True)
class QuarterRow:
    """A quarterly row: ``{quarter: tag it was reported under}`` for this year."""

    tags: Mapping[int, str]
    label: str = ""
    #: ``{quarter: label it was printed under}``
    printed: Mapping[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Pairing:
    """``row`` takes the Q4; ``sources`` says which row holds each quarter."""

    row: Any
    sources: Mapping[int, Any] = field(default_factory=dict)


def _main_row(tag: str, linked: Any, rows: Mapping[Any, QuarterRow]) -> Any:
    """The row that reports ``tag`` in most quarters; the linked row unless one other
    clearly has more. A tag used once for a smaller line must not give that quarter."""
    held = {
        i: sum(1 for q in QUARTERS if tag_key(row.tags.get(q) or "") == tag)
        for i, row in rows.items()
    }
    own = held.pop(linked, 0)
    most = max(held.values(), default=0)
    best = [i for i, n in held.items() if n == most]
    return best[0] if own and most > own and len(best) == 1 else linked


def _pair_one(
    line: AnnualLine,
    rows: Mapping[Any, QuarterRow],
    others: set[str],
    claimed: set[Any],
) -> Optional[Pairing]:
    tag = tag_key(line.tag)
    line = replace(line, linked=_main_row(tag, line.linked, rows))
    linked = rows.get(line.linked)
    sources: dict[int, Any] = {}
    not_ours = False
    for quarter in QUARTERS:
        mine = (
            tag_key(linked.tags[quarter]) if linked and quarter in linked.tags else None
        )
        if mine is not None and (not mine or mine == tag):
            sources[quarter] = line.linked
            continue
        same_tag = [
            i
            for i, row in rows.items()
            if i != line.linked and tag_key(row.tags.get(quarter) or "") == tag
        ]
        if len(same_tag) > 1:
            return None  # cannot tell which row it is
        if same_tag:
            sources[quarter] = same_tag[0]
        elif mine is not None and mine in others:
            not_ours = True  # another line of the year reports these quarters
        elif mine is not None:
            sources[quarter] = line.linked  # only renamed
        elif line.label:
            same_label = [
                i
                for i, row in rows.items()
                if i not in claimed
                and row.label == line.label
                and quarter in row.tags
                and tag_key(row.tags[quarter]) not in others
            ]
            if len(same_label) > 1:
                return None
            if same_label:
                sources[quarter] = same_label[0]
    if not sources:
        return None if not_ours or line.linked is None else Pairing(line.linked)
    held = Counter(sources.values())
    row = max(held, key=lambda i: (held[i], i == line.linked))
    return Pairing(row, sources)


def _printed_as(
    annual: Mapping[Any, AnnualLine], rows: Mapping[Any, QuarterRow]
) -> dict[Any, Pairing]:
    """Lines whose linked row holds only quarters printed under the line's own label.

    There the label says more than the tag, which the filer used for another line in its
    10-Qs (D-322). A label that a second line or row has too says nothing.
    """
    labels = Counter(line.label for line in annual.values() if line.label)
    holders = Counter(
        label for row in rows.values() for label in set(row.printed.values()) if label
    )
    found: dict[Any, Pairing] = {}
    for key, line in annual.items():
        row = rows.get(line.linked)
        if row is None or not row.printed or set(row.printed) != set(row.tags):
            continue
        if set(row.printed.values()) != {line.label}:
            continue
        if labels[line.label] == holders[line.label] == 1:
            found[key] = Pairing(
                line.linked, {q: line.linked for q in QUARTERS if q in row.tags}
            )
    return found


def pair_quarters(
    annual: Mapping[Any, AnnualLine], rows: Mapping[Any, QuarterRow]
) -> dict[Any, Pairing]:
    """The quarters of every annual line of one statement and fiscal year.

    A line whose quarters cannot be told for certain is left out: it gets no Q4.
    """
    count = Counter(tag_key(line.tag) for line in annual.values() if line.tag)
    claimed = {line.linked for line in annual.values() if line.linked is not None}
    found = _printed_as(annual, rows)
    settled = {pairing.row for pairing in found.values()}
    rows = {i: row for i, row in rows.items() if i not in settled}
    for key, line in annual.items():
        if key in found:
            continue
        if not line.tag or count[tag_key(line.tag)] > 1:
            if line.linked is not None:
                held = rows.get(line.linked)
                own = [q for q in QUARTERS if held and q in held.tags]
                found[key] = Pairing(line.linked, dict.fromkeys(own, line.linked))
            continue
        others = set(count) - {tag_key(line.tag)}
        pairing = _pair_one(line, rows, others, claimed)
        if pairing is not None:
            found[key] = pairing
    # one row takes the Q4 of one line: the line with the most quarters in it
    best: dict[Any, Any] = {}
    for key, pairing in found.items():
        rival = best.get(pairing.row)
        if rival is None or _strength(pairing, annual[key]) > _strength(
            found[rival], annual[rival]
        ):
            best[pairing.row] = key
    return {key: p for key, p in found.items() if best[p.row] == key}


def _strength(pairing: Pairing, line: AnnualLine) -> tuple[int, bool]:
    return (
        sum(1 for row in pairing.sources.values() if row == pairing.row),
        pairing.row == line.linked,
    )


def group_changed(
    annual: Mapping[Any, float], quarters: Mapping[Any, Mapping[int, float]]
) -> bool:
    """True when the members of a breakdown were redefined between the quarters and the
    year: a member that only ever grows would have to shrink in the fourth quarter."""
    for member, total in annual.items():
        held = quarters.get(member) or {}
        figures = [held[q] for q in QUARTERS if q in held]
        if len(figures) < len(QUARTERS) or total < 0 or min(figures) < 0:
            continue
        everyone = [
            *annual.values(),
            *(v for h in quarters.values() for v in h.values()),
        ]
        spent = sum(figures)
        if min(everyone) >= 0 and spent - total > max(0.005 * total, 1.0):
            return True
    return False
