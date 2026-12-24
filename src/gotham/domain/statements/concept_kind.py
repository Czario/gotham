"""What kind of number a concept is, and so how its Q4 is found (D-184).

``Q4 = annual - (Q1 + Q2 + Q3)`` is right only for amounts earned over a period.
Other lines need another rule:

* ``FLOW``: revenue, expenses, profit, dividends per share. Q4 = annual - Q1..Q3.
* ``SHARES_ON_DATE``: shares outstanding on a date. Q4 = the annual figure.
* ``WEIGHTED_SHARES``: a weighted-average share count. The annual figure is the
  average of the four quarters, so Q4 = 4 x annual - (Q1 + Q2 + Q3). Copying the
  annual figure gives a Q4 count that is wrong whenever the count changes in the year.
* ``EPS``: earnings per share. It is not additive (the share count changes and
  each figure is rounded to a cent), so Q4 = Q4 net income / Q4 weighted shares.
* ``RATE``: margins, ratios, percentages, and tax rates. Not additive and not
  derivable by subtracting quarters from the annual rate.

Pure rules, no I/O.
"""

from __future__ import annotations

import math
from enum import Enum
from typing import Optional, Sequence

__all__ = [
    "ConceptKind",
    "classify",
    "eps_inputs",
    "q4_eps",
    "q4_weighted_shares",
]


class ConceptKind(str, Enum):
    FLOW = "flow"
    SHARES_ON_DATE = "shares_on_date"
    WEIGHTED_SHARES = "weighted_shares"
    EPS = "eps"
    RATE = "rate"


_RATE_SUBSTRINGS = (
    "margin",
    "percent",
    "effectiveincometaxrate",
    "taxrate",
    "dividendyield",
)


_EPS_NAMES = {
    "earningspersharebasic",
    "earningspersharediluted",
    "earningspersharebasicanddiluted",
}


def _local(concept: str) -> str:
    return (concept or "").split(":")[-1].lower()


def classify(concept: str) -> ConceptKind:
    """The kind of *concept* (a prefixed or bare tag name)."""
    low = _local(concept)
    if low in _EPS_NAMES:
        return ConceptKind.EPS
    if low.endswith("ratio") or any(token in low for token in _RATE_SUBSTRINGS):
        return ConceptKind.RATE
    # us-gaap names one of them "...NumberOfShareOutstanding...", without the "s"
    if "weightedaveragenumber" in low and "share" in low:
        return ConceptKind.WEIGHTED_SHARES
    # other per-share lines (dividends, income from continuing operations per
    # share) keep the subtraction: dividends are additive, and the others have
    # a numerator that is not net income
    if "pershare" in low or "perbasicshare" in low or "perdilutedshare" in low:
        return ConceptKind.FLOW
    if "shares" in low:
        return (
            ConceptKind.WEIGHTED_SHARES
            if "weightedaverage" in low
            else ConceptKind.SHARES_ON_DATE
        )
    return ConceptKind.FLOW


# net income lines tried in order, by whose profit the EPS is
_BASIC_NUMERATORS = (
    "NetIncomeLossAvailableToCommonStockholdersBasic",
    "NetIncomeLoss",
)
_DILUTED_NUMERATORS = (
    "NetIncomeLossAvailableToCommonStockholdersDiluted",
    *_BASIC_NUMERATORS,
)
_BASIC_SHARES = (
    "WeightedAverageNumberOfSharesOutstandingBasic",
    "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
    "WeightedAverageNumberOfSharesOutstandingBasicAndDiluted",
)
_DILUTED_SHARES = (
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
    "WeightedAverageNumberOfSharesOutstandingBasicAndDiluted",
)


def eps_inputs(concept: str) -> Optional[tuple[Sequence[str], Sequence[str]]]:
    """``(net income tags, weighted share tags)`` to divide for *concept*'s Q4, in
    the order to try them, or ``None`` when *concept* is not a derivable EPS."""
    low = _local(concept)
    if low == "earningspersharebasic":
        return _BASIC_NUMERATORS, _BASIC_SHARES
    if low in ("earningspersharediluted", "earningspersharebasicanddiluted"):
        return _DILUTED_NUMERATORS, _DILUTED_SHARES
    return None


def q4_weighted_shares(
    annual: float,
    q1: float,
    q2: float,
    q3: float,
    *,
    ndigits: int = 0,
    splits: Sequence[float] = (),
) -> Optional[float]:
    """``4 x annual - (Q1 + Q2 + Q3)``; ``None`` when the result is not positive
    (the quarters do not average to the annual figure, so it cannot be trusted).

    The year and some quarters can count shares after a stock split and the others before
    it. The result is then far from all of them, and those quarters are first counted
    like the year (D-323). New shares sold in a year give no such result.

    ``splits`` are the ratios of the known splits since the year began, oldest first
    (D-344). They also find a three-for-two split, which gives no far result.
    """
    quarters = [_on_basis_of(annual, q, splits) for q in (q1, q2, q3)]
    result = 4.0 * annual - sum(quarters)
    if not 0 < result <= _FAR * max(annual, *quarters):
        quarters = [_like(annual, q) for q in quarters]
        result = 4.0 * annual - sum(quarters)
        if result > _TOO_FAR * max(annual, *quarters):
            return None
    return round(result, ndigits) if result > 0 else None


#: a fourth quarter this much above every other figure can be a split; a large purchase
#: paid in shares gives one too, but never twice as much
_FAR = 1.4
_TOO_FAR = 2.0
_NEAR_SPLIT = 0.1


#: shares seldom change by more than this within a year without a split
_SAME_BASIS = math.log(1.25)


def _on_basis_of(annual: float, quarter: float, splits: Sequence[float]) -> float:
    """``quarter`` times the splits that only one of the two figures counts."""
    if annual <= 0 or quarter <= 0:
        return quarter
    runs = [
        math.prod(splits[i:j])
        for i in range(len(splits))
        for j in range(i + 1, len(splits) + 1)
    ]

    def off(factor: float) -> float:
        return abs(math.log(quarter * factor / annual))

    best = min([1.0, *runs, *(1 / r for r in runs)], key=off)
    return quarter * best if off(best) < _SAME_BASIS else quarter


def _like(annual: float, quarter: float) -> float:
    """``quarter`` times the whole number (or its inverse) that makes it like the year."""
    if annual <= 0 or quarter <= 0:
        return quarter
    up = annual >= quarter
    ratio = annual / quarter if up else quarter / annual
    split = round(ratio)
    if split < 2 or abs(ratio / split - 1) > _NEAR_SPLIT:
        return quarter
    return quarter * split if up else quarter / split


def q4_eps(
    q4_net_income: float, q4_shares: float, *, ndigits: int = 2
) -> Optional[float]:
    """``Q4 net income / Q4 weighted shares`` rounded to a cent, or ``None``."""
    if not q4_shares or q4_shares <= 0:
        return None
    return round(q4_net_income / q4_shares, ndigits)
