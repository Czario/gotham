"""Two lines whose quarterly rows carry each other's ``line_id`` (D-266).

The annual and the quarterly row of a line are joined by tag when they are first seen. A
company that files a total once under the tag of one of its parts joins the quarterly
total to the annual part for good, and the annual total to whatever row used its tag
next. The tags the figures were filed under over the years show it. Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, NamedTuple, Optional

from gotham.domain.concepts.line_match import tag_key

__all__ = ["RowTags", "crossed_lines"]

#: a year of quarters: fewer figures do not show what a line is
_ENOUGH = 4


class RowTags(NamedTuple):
    """A row of a statement: its line and the tag of each of its figures."""

    row_id: Any
    line_id: str
    tags: tuple[str, ...]


def _counts(row: RowTags) -> Counter[str]:
    return Counter(tag_key(t) for t in row.tags if t)


def _main(row: RowTags) -> Optional[str]:
    """The tag of more than half of the figures."""
    counts = _counts(row)
    tag, most = max(counts.items(), key=lambda kv: kv[1], default=("", 0))
    return tag if most * 2 > sum(counts.values()) else None


def crossed_lines(
    annual: Iterable[RowTags], quarterly: Iterable[RowTags]
) -> dict[Any, str]:
    """``{quarterly row_id: line_id}`` for the rows of one statement to put right: two
    rows exchange their lines, or one takes the line that has no quarterly row."""
    years = {r.line_id: r for r in annual}
    quarters: dict[str, Optional[RowTags]] = {}
    for row in quarterly:
        quarters[row.line_id] = None if row.line_id in quarters else row
    by_tag: dict[Optional[str], list[str]] = {}
    for line_id, row in years.items():
        by_tag.setdefault(_main(row), []).append(line_id)

    moves: dict[Any, str] = {}
    for line_id, row in quarters.items():
        if row is None or line_id not in years or row.row_id in moves:
            continue
        tag = _main(row)
        homes = by_tag.get(tag, []) if tag else []
        if len(homes) != 1 or homes[0] == line_id or _main(years[line_id]) is None:
            continue
        if homes[0] in quarters and quarters[homes[0]] is None:
            continue
        other = quarters.get(homes[0])
        if other is not None and other.row_id in moves:
            continue
        counts = _counts(row)
        held = counts[str(tag)]
        # what speaks against it: the tag in the other row, or the tag of the line it has
        rival = (
            _counts(other)[str(tag)] if other else counts[str(_main(years[line_id]))]
        )
        # for a line no other row holds, exactly twice as often is enough
        if held >= _ENOUGH and (
            held > 2 * rival or (other is None and held == 2 * rival)
        ):
            moves[row.row_id] = homes[0]
            if other:
                moves[other.row_id] = line_id
    return moves
