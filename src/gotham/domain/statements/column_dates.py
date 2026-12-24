"""Which figures belong to the column a filing reports (D-273).

A line takes the latest figure its tag has in the filing. A tag the company stopped
using is still there for the year before, so its latest figure is last year's. The other
lines of the statement tell the date of the column. Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Iterable, Optional

__all__ = ["column_date", "is_other_date"]

_MIN_LINES = 5
# a 52/53-week year and a calendar date of the same column differ by a few days
_SAME_COLUMN_DAYS = 20


def column_date(ends: Iterable[Optional[datetime]]) -> Optional[datetime]:
    """The date most lines of a statement end on; None when no date stands out."""
    known = [end for end in ends if end is not None]
    if len(known) < _MIN_LINES:
        return None
    date, count = Counter(known).most_common(1)[0]
    return date if 2 * count > len(known) else None


def is_other_date(end: Optional[datetime], column: Optional[datetime]) -> bool:
    """True when a figure is known to be of another column."""
    if end is None or column is None:
        return False
    return abs((end - column).days) > _SAME_COLUMN_DAYS
