"""The quarterly subtraction, in one place (C14, DUP-12, D-70).

Every pipeline turns a cumulative figure into a three-month one the same way:
the year-to-date (or annual) value minus the quarters before it.

* De-accumulation: ``Q2 = YTD6 - Q1``, ``Q3 = YTD9 - (Q1 + Q2)``.
* Q4: ``Q4 = Annual - (Q1 + Q2 + Q3)``.

Which concepts are subtracted (flows) and which are copied (balances, share
counts, cash) is decided by each caller; those rules differ on purpose
(XBRL vs earnings) and stay with them. Pure arithmetic: no I/O.
"""

from __future__ import annotations

from typing import Optional, Sequence, Union

Number = Union[int, float]

__all__ = ["q4_from_annual", "quarter_from_ytd", "ytd_in_stored_sign"]


def quarter_from_ytd(
    ytd: Number,
    prior_quarters: Sequence[Number],
    *,
    start: Optional[Number] = None,
    ndigits: Optional[int] = None,
) -> Number:
    """``ytd - (p1 + p2 + ...)``, the priors added left to right.

    *start*: add the priors onto it, as ``sum(priors, start)`` does (the
    earnings tool used ``sum``, which starts at ``0`` and so turns an all
    ``-0.0`` prior into ``0.0``); without it the first prior is the start,
    as in ``q1 + q2``. *ndigits*: ``round`` the result, as the XBRL Q4 and the
    earnings tool do. With no priors the value is returned (rounded).
    """
    priors = list(prior_quarters)
    if start is not None:
        total: Optional[Number] = start
        for p in priors:
            total = total + p
    elif priors:
        total = priors[0]
        for p in priors[1:]:
            total = total + p
    else:
        total = None
    result = ytd if total is None else ytd - total
    return round(result, ndigits) if ndigits is not None else result


def ytd_in_stored_sign(
    ytd: Number,
    prior_quarters: Sequence[Number],
    quarter: Number,
    printed: Optional[Number] = None,
) -> Number:
    """*ytd* with the sign its stored quarters use (D-219).

    A later filing repeats a year-to-date figure, and may give a payment as a plain
    amount where the stored quarters hold it as printed, in brackets. Subtracting
    one from the other would add them. *quarter* is the stored figure of the quarter
    the year-to-date ends in: the sign that lands nearer to the stored total is used.

    *printed* is the figure in the stored sign when both filings say how they print
    the line. It decides unless the figure is the stored total itself: a restated
    figure can really change direction (D-265).
    """
    total = sum(prior_quarters) + quarter
    if printed is not None and abs(-printed - total) > max(abs(total) * 0.005, 1.0):
        return printed
    return -ytd if abs(-ytd - total) < abs(ytd - total) else ytd


def q4_from_annual(
    annual: Number,
    q1: Number,
    q2: Number,
    q3: Number,
    *,
    ndigits: Optional[int] = None,
) -> Number:
    """``Annual - (Q1 + Q2 + Q3)``; *ndigits* as in ``quarter_from_ytd``."""
    return quarter_from_ytd(annual, (q1, q2, q3), ndigits=ndigits)
