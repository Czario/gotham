"""Share counts a filer tagged in thousands as if they were single shares (D-314).

A page headed "in thousands" shows 594,802 shares, and the tag says 594,802 and not
594,802,000. The same statement proves it: profit divided by the profit per share is the
number of shares, and it is a thousand times as much. The kind of a figure is read from
the words of its tag, so it works for any taxonomy and for a company's own tags.
Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Mapping, Optional

__all__ = ["share_factors"]

_PER_SHARE = re.compile(r"(Earnings|Income|Profit|Loss)\w*Per\w*Share")
_COUNT = re.compile(r"WeightedAverage\w*Shares?|Shares?\w*WeightedAverage")
#: shares added by dilution, not a count of all shares
_EXTRA = re.compile(r"Adjustment|Incremental|Dilutive")
_PROFIT = re.compile(r"^(NetIncomeLoss|ProfitLoss|NetEarnings|NetLoss)")
_FACTORS = (1_000, 1_000_000)
#: a profit per share has two decimals: below five cents it proves no size
_SMALLEST = 0.05
_SLACK = 0.12
#: a profit below this part of the largest one is not the profit of all shares
_SAME_PROFIT = 0.05
#: basic and diluted counts differ, but not by more than this
_ONE_SIZE = 3


def _is_diluted(tag: str) -> bool:
    return "Dilut" in tag or "Adjusted" in tag


def share_factors(figures: Mapping[str, Optional[float]]) -> dict[str, int]:
    """``{share count: what to multiply it by}``; the names are local tags.

    Afterwards all share counts of the statement must be of one size. When they are not,
    something else is wrong and nothing changes.
    """
    given = {tag: value for tag, value in figures.items() if value}
    profits = [v for tag, v in given.items() if _PROFIT.search(tag)]
    # a minority's part, or a profit tagged in thousands itself, says nothing here
    largest = max(map(abs, profits), default=0)
    profits = [v for v in profits if abs(v) >= largest * _SAME_PROFIT]
    rates = {
        tag: v
        for tag, v in given.items()
        if _PER_SHARE.search(tag) and abs(v) >= _SMALLEST
    }
    counts = {
        tag: abs(v)
        for tag, v in given.items()
        if _COUNT.search(tag) and not _PER_SHARE.search(tag)
    }
    whole = {tag: v for tag, v in counts.items() if not _EXTRA.search(tag)}
    proven = {
        tag: factor
        for tag, count in whole.items()
        if (factor := _factor(count, profits, _rates_for(tag, rates))) is not None
    }
    factors = {f for f in proven.values() if f > 1}
    if len(factors) != 1:
        return {}
    factor = factors.pop()
    small = [whole[tag] for tag, f in proven.items() if f > 1]
    # a count that proves nothing itself goes with those of its size
    for tag, count in whole.items():
        if tag not in proven:
            alike = _one_size([count, *small])
            proven[tag] = factor if alike else 1
    if not _one_size([whole[tag] * f for tag, f in proven.items()]):
        return {}
    found = {tag: factor for tag, f in proven.items() if f > 1}
    if len(found) == len(whole):  # what dilution adds is written like the rest
        found |= {tag: factor for tag in counts if tag not in whole}
    return found


def _rates_for(tag: str, rates: Mapping[str, float]) -> list[float]:
    return [v for name, v in rates.items() if _is_diluted(name) == _is_diluted(tag)]


def _one_size(counts: list[float]) -> bool:
    return max(counts) <= min(counts) * _ONE_SIZE


def _factor(count: float, profits: list[float], rates: list[float]) -> Optional[int]:
    """How many times too small ``count`` is; None when the figures do not say one thing."""
    fits = {
        factor
        for profit in profits
        for rate in rates
        for factor in (1, *_FACTORS)
        if abs(abs(profit / rate / count) / factor - 1) <= _SLACK
    }
    return fits.pop() if len(fits) == 1 else None
