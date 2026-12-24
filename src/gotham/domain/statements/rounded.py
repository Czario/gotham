"""A later filing that repeats an exact figure in full millions (D-329). Pure: no I/O.

A filer goes from thousands to millions. Its next filings give the earlier periods again,
now rounded, and a rounded figure among exact ones leaves a gap in every sum. It is no
restatement: the exact figure stays.
"""

from __future__ import annotations

from typing import Collection, Mapping, Optional

__all__ = ["exact_quarters", "in_millions", "is_rounding_of"]

_UNIT = 1e6
#: a filer moves a rounded figure by one more unit to make its column add up
_FORCED = 1.5 * _UNIT
_SMALL = 0.05


def in_millions(value: float) -> bool:
    return abs(value / _UNIT - round(value / _UNIT)) < 1e-6


def is_rounding_of(rounded: Optional[float], exact: Optional[float]) -> bool:
    """``rounded`` is ``exact`` in full millions, at most forced by one."""
    if not rounded or not exact or rounded * exact < 0:
        return False
    if not in_millions(rounded) or in_millions(exact):
        return False
    apart = abs(rounded - exact)
    return apart < _UNIT or (apart <= _FORCED and apart <= _SMALL * abs(exact))


def exact_quarters(
    now: Mapping[int, float], first: Mapping[int, float], changed: Collection[int]
) -> dict[int, float]:
    """``{quarter: its exact figure}`` for quarters a later filing gave in millions.

    A cash flow filing gives the year to date, so a quarter is changed by the rounding of
    two figures and is itself not round. The years to date are compared, and the exact one
    less the quarters before is the quarter; those may have been restated for real.
    ``first``: the figures first filed; ``changed``: the quarters given again.
    """
    found: dict[int, float] = {}
    for quarter in (1, 2, 3):
        so_far = range(1, quarter + 1)
        if not all(q in now and q in first for q in so_far):
            break
        ytd, exact = (sum(of[q] for q in so_far) for of in (now, first))
        if quarter not in changed or not is_rounding_of(ytd, exact):
            continue
        before = sum(found.get(q, now[q]) for q in range(1, quarter))
        found[quarter] = round(exact - before, 6)
    return found
