"""Share figures of all periods on the share basis of today (D-344).

A filing counts shares as they were when it was filed, and a later filing restates only the
two or three years it repeats. A row of earnings per share is therefore on several bases.
The filed figure stays; beside it goes the same figure after every later split.

Which splits are in a figure is read from its filing. Where that leaves a choice (only the
year of the filing is known), or an older load already adjusted the figure, its size decides:
share counts are compared with the periods after them, and earnings per share with the
profit and the share count. Pure: no I/O.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import Enum
from fractions import Fraction
from statistics import median
from typing import Any, Hashable, Iterable, Mapping, Optional, Sequence

from gotham.domain.statements.concept_kind import ConceptKind, classify

__all__ = [
    "COLLECTION",
    "Adjusted",
    "Period",
    "ShareFigure",
    "ShareLine",
    "Split",
    "SplitStatus",
    "adjust_for_splits",
    "check_splits",
    "load_splits",
    "ratios_since",
    "share_line",
    "stock_split",
]

#: filled by the price service: one document per ticker and split
COLLECTION = "stock_splits"

#: a split this soon after a period ended is usually in the filing of the period
_FILED_WITHIN = timedelta(days=45)
#: shares seldom change by more than this between periods without a split
_FITS = math.log(1.5)
#: what the filing says is overruled only by a factor that fits better by this much
_CLEARLY = math.log(1.9)
#: two counts this near are the same number of shares, more or less
_SAME = math.log(1.3)
#: a count further from the others than this is wrong for another reason
_TOO_FAR = math.log(3.0)
_THOUSAND = math.log(1000.0)


@dataclass(frozen=True)
class Split:
    date: date
    #: new shares for one old share: 10 for ten-for-one, 1/10 for a reverse split
    ratio: Fraction

    @property
    def label(self) -> str:
        return f"{self.ratio.numerator}-for-{self.ratio.denominator}"

    def as_record(self) -> dict[str, Any]:
        """What is stored and shown."""
        return {
            "date": self.date.isoformat(),
            "ratio": float(self.ratio),
            "label": self.label,
        }


def stock_split(day: date, ratio: float) -> Optional[Split]:
    """The split, or ``None`` when ``ratio`` is no split.

    Price sources also list a spin-off as a ratio, such as 1.196. No filing restates its
    shares for one. A split gives a simple number of shares, up to rounding (1.998 is 2).
    """
    if not math.isfinite(ratio) or ratio <= 0:
        return None
    size = max(ratio, 1 / ratio)
    if size <= 1.2:
        return None
    for old in range(1, 5):
        new = round(size * old)
        if abs(new / (size * old) - 1) < 2e-3:
            simple = Fraction(new, old)
            return Split(day, simple if ratio > 1 else 1 / simple)
    return None


def load_splits(db: Any, cik: str) -> tuple[Split, ...]:
    """The splits of a company, oldest first. One day counts once."""
    found: dict[date, Split] = {}
    for doc in db[COLLECTION].find({"cik": cik}):
        day, ratio = doc.get("date"), doc.get("ratio")
        if isinstance(day, datetime) and isinstance(ratio, (int, float)):
            split = stock_split(day.date(), float(ratio))
            if split is not None:
                found.setdefault(split.date, split)
    return tuple(found[day] for day in sorted(found))


def ratios_since(splits: Iterable[Split], year_end: Any) -> tuple[float, ...]:
    """The ratios of the splits that some figures of the year that ended on ``year_end``
    can count and others not."""
    if not isinstance(year_end, datetime):
        return ()
    start = year_end.date() - timedelta(days=370)
    return tuple(float(s.ratio) for s in splits if s.date > start)


class ShareLine(str, Enum):
    #: the weighted average of all shares
    WHOLE_COUNT = "whole_count"
    #: a part of the shares, or shares on a date
    COUNT = "count"
    EPS = "eps"
    PER_SHARE = "per_share"

    @property
    def per_share(self) -> bool:
        return self in (ShareLine.EPS, ShareLine.PER_SHARE)


_NO_LINE = re.compile(r"(Member|Axis|Domain|Table|LineItems|Abstract|Segmentation)$")
#: a split does not change these, or changes them by its own terms
_NOT_SPLIT = re.compile(r"Preferred|Preference|Authorized|ParOrStated|ParValue")
_PER_SHARE = re.compile(r"Per(Outstanding)?(Basic|Diluted|BasicAndDiluted)?Share")
_PART = re.compile(r"Adjustment|Incremental|Dilutive|Antidilutive")
_COMMON_ON_DATE = re.compile(
    r"^(Common|Ordinary)\w*Shares?\w*(Outstanding|Issued)|^Treasury\w*Shares$"
)


def share_line(tag: str, statement_type: str) -> Optional[ShareLine]:
    """What a split does to the line named ``tag``; ``None`` for an amount of money."""
    local = (tag or "").split(":")[-1]
    if _NO_LINE.search(local) or _NOT_SPLIT.search(local):
        return None
    if statement_type == "balancesheet":
        return ShareLine.COUNT if _COMMON_ON_DATE.search(local) else None
    if statement_type != "income":
        return None
    kind = classify(local)
    if kind is ConceptKind.EPS:
        return ShareLine.EPS
    if local.startswith("Antidilutive"):
        return ShareLine.COUNT
    if kind is ConceptKind.WEIGHTED_SHARES:
        return ShareLine.COUNT if _PART.search(local) else ShareLine.WHOLE_COUNT
    if _PER_SHARE.search(local):
        return ShareLine.PER_SHARE
    if re.search(r"Incremental\w*Shares", local):
        return ShareLine.COUNT
    return None


@dataclass(frozen=True)
class Period:
    cadence: str
    year: int
    #: 0 for a year
    quarter: int
    end: date


@dataclass(frozen=True)
class ShareFigure:
    key: Hashable
    #: the same for one line in every period and cadence
    line: str
    kind: ShareLine
    period: Period
    value: float
    #: the filing ``value`` was read from
    filing: str = ""
    filed_on: Optional[date] = None
    filed_year: Optional[int] = None
    #: worked out from the year and its other quarters
    calculated: bool = False
    #: a slice of the line, such as one class of shares
    part: bool = False
    diluted: bool = False


class SplitStatus(str, Enum):
    ADJUSTED = "adjusted"
    NOT_NEEDED = "not_needed"
    #: the figures do not say which splits are in it: show the filed figure
    REVIEW = "review"


@dataclass(frozen=True)
class Adjusted:
    value: float
    #: share counts were multiplied by it, per-share figures divided
    factor: Fraction
    status: SplitStatus
    splits: tuple[Split, ...]

    def as_record(self) -> dict[str, Any]:
        """What is stored and shown."""
        return {
            "value": self.value,
            "factor": float(self.factor),
            "status": self.status.value,
            "splits": [split.as_record() for split in self.splits],
        }


def _factor(splits: Sequence[Split]) -> Fraction:
    return math.prod((s.ratio for s in splits), start=Fraction(1))


def _off(ratio: float) -> float:
    """How far a ratio is from one. A figure stored in thousands is not far for that."""
    off = math.log(ratio)
    return abs(off - round(off / _THOUSAND) * _THOUSAND)


def _in_scale_of(count: float, other: float) -> float:
    """``count`` in the unit of ``other``: some counts are stored in thousands."""
    return count / math.exp(round(math.log(count / other) / _THOUSAND) * _THOUSAND)


@dataclass(frozen=True)
class _Choices:
    """The splits after the end of a period, and from which one on they may be missing."""

    after: tuple[Split, ...]
    #: ``after[start:]`` is to be applied; the filing allows these starts
    allowed: tuple[int, ...]
    #: the start to take when nothing else tells
    usual: int

    @classmethod
    def of(cls, figure: ShareFigure, splits: Sequence[Split]) -> "_Choices":
        end = figure.period.end
        after = tuple(s for s in splits if s.date > end)
        inside = [_inside(s, figure) for s in after]
        first = next((i for i, known in enumerate(inside) if known is not True), None)
        first = len(after) if first is None else first
        last = first
        while last < len(after) and inside[last] is None:
            last += 1
        soon = sum(s.date <= end + _FILED_WITHIN for s in after)
        return cls(after, tuple(range(first, last + 1)), min(max(soon, first), last))

    def factor(self, start: int) -> Fraction:
        return _factor(self.after[start:])

    def nearest(self, off: Any) -> Optional[int]:
        """The start whose factor fits; ``off`` says how far a factor is from right.

        An older load restated figures and still named their first filing. So a factor the
        filing does not allow is taken when only that one fits.
        """
        sizes = {i: off(float(self.factor(i))) for i in range(len(self.after) + 1)}
        best = min(self.allowed, key=lambda i: sizes[i])
        if sizes[best] < _FITS:
            return best
        limit = min(_FITS, sizes[best] - _CLEARLY)
        others = [i for i in sizes if i > self.allowed[-1] and sizes[i] < limit]
        return min(others, key=lambda i: sizes[i]) if others else None


def _inside(split: Split, figure: ShareFigure) -> Optional[bool]:
    """Whether the filing of ``figure`` counts shares after ``split``; None: not known."""
    if figure.filed_on is not None:
        if split.date <= figure.filed_on:
            return True
        return False if split.date > figure.filed_on + timedelta(days=30) else None
    # a year before the period ended is not that of its filing
    if figure.filed_year is None or figure.filed_year < figure.period.end.year:
        return None
    if split.date.year == figure.filed_year:
        return None
    return split.date.year < figure.filed_year


@dataclass(frozen=True)
class _Decision:
    start: int
    sure: bool


def _implied_count(figure: ShareFigure, profit: Optional[float]) -> Optional[float]:
    """Profit divided by the profit per share; ``None`` for a rate too small to say."""
    if not profit or profit * figure.value <= 0 or abs(figure.value) < 0.05:
        return None
    return profit / figure.value


def check_splits(
    figures: Iterable[ShareFigure],
    splits: Iterable[Split],
    profits: Mapping[Period, float],
) -> tuple[Split, ...]:
    """The splits that the company's own share counts do not speak against.

    Price sources give some spin-offs a ratio of exactly two, and the shares stay as many
    as they were. A ratio like 4-for-3 is more often a spin-off than a split, so it needs
    a proof. Where an older load already adjusted all counts there is no jump either, and
    then there is nothing to adjust.
    """
    sized: list[tuple[ShareFigure, float]] = []
    for figure in figures:
        if figure.part or figure.calculated or not figure.value:
            continue
        if figure.kind is ShareLine.WHOLE_COUNT:
            sized.append((figure, abs(figure.value)))
        elif figure.kind is ShareLine.EPS:
            count = _implied_count(figure, profits.get(figure.period))
            if count:
                sized.append((figure, count))
    kept = []
    for split in splits:
        proven = refuted = False
        after = [
            (f, count)
            for f, count in sized
            if split.date <= f.period.end <= split.date + timedelta(days=400)
        ]
        for before, count in sized:
            age = split.date - before.period.end
            if not timedelta(0) < age <= timedelta(days=500):
                continue
            if _inside(split, before) is not False:
                continue
            later = [(f.period.end, c) for f, c in after if f.line == before.line]
            if not later:
                continue
            grown = min(later)[1] / count
            as_split, as_none = _off(grown / float(split.ratio)), _off(grown)
            proven |= as_split < min(as_none, _SAME)
            refuted |= as_none < min(as_split, _SAME)
        simple = min(split.ratio.numerator, split.ratio.denominator) <= 2
        if proven or (simple and not refuted):
            kept.append(split)
    return tuple(kept)


def adjust_for_splits(
    figures: Iterable[ShareFigure],
    splits: Iterable[Split],
    profits: Mapping[Period, float],
) -> dict[Hashable, Adjusted]:
    """``{key: adjusted figure}``, only for figures of a period with a later split.

    ``profits`` is the net income of each period.
    """
    ordered = sorted(splits, key=lambda s: s.date)
    by_period: dict[Period, list[ShareFigure]] = {}
    for figure in _with_filings(figures):
        by_period.setdefault(figure.period, []).append(figure)
    # newest first; a year before its fourth quarter, which is worked out from it
    periods = sorted(by_period, key=lambda p: (-p.end.toordinal(), p.quarter))

    counts: list[tuple[date, float]] = []
    found: dict[Hashable, Adjusted] = {}
    for n, period in enumerate(periods):
        here = sorted(by_period[period], key=_order)
        decided: list[tuple[ShareFigure, _Choices, _Decision]] = []
        size: Optional[float] = None
        for figure in here:
            choices = _Choices.of(figure, ordered)
            if figure.kind is ShareLine.WHOLE_COUNT and not figure.part:
                near = _usual_size(counts)
                if near is None and len(choices.allowed) > 1:
                    older = (by_period[p] for p in periods[n + 1 :])
                    near = _count_before(period, older, ordered)
                decision = _of_count(figure, choices, near)
                adjusted = abs(figure.value) * float(choices.factor(decision.start))
                if size is None and adjusted:
                    if near is None or _off(adjusted / near) < _TOO_FAR:
                        size = adjusted
            else:
                decision = None
                if figure.kind is ShareLine.EPS and not figure.part:
                    near = (
                        size or _count_near(period.end, counts) or _usual_size(counts)
                    )
                    decision = _of_eps(figure, choices, near, profits.get(period))
                decision = decision or _like_others(figure, choices, decided)
                if size is None and decision.sure and figure.kind is ShareLine.EPS:
                    count = _implied_count(figure, profits.get(period))
                    if count and not figure.part and not figure.calculated:
                        size = count * float(choices.factor(decision.start))
            decided.append((figure, choices, decision))
        if size is not None:
            counts.append((period.end, size))
        for figure, choices, decision in decided:
            if choices.after:
                found[figure.key] = _adjusted(figure, choices, decision)
    _redo_fourth_quarters(by_period, found)
    return found


def _with_filings(figures: Iterable[ShareFigure]) -> list[ShareFigure]:
    """A calculated fourth quarter counts shares like the year it was worked out from."""
    known = list(figures)
    years = {
        (f.line, f.period.year): f for f in known if not f.period.quarter and f.filing
    }
    out = []
    for figure in known:
        year = years.get((figure.line, figure.period.year))
        if year and figure.period.quarter == 4 and not figure.filing:
            figure = replace(
                figure,
                filing=year.filing,
                filed_on=year.filed_on,
                filed_year=year.filed_year,
                calculated=True,
            )
        out.append(figure)
    return out


def _usual_size(counts: list[tuple[date, float]]) -> Optional[float]:
    if not counts:
        return None
    last = counts[-1][1]
    return median(_in_scale_of(count, last) for _, count in counts[-3:])


def _order(figure: ShareFigure) -> tuple[int, bool, bool]:
    """Counts of all shares first, the diluted one before the basic one."""
    rank = {ShareLine.WHOLE_COUNT: 0, ShareLine.EPS: 1}.get(figure.kind, 2)
    return (rank + 3 * figure.part, figure.calculated, not figure.diluted)


def _of_count(
    figure: ShareFigure, choices: _Choices, near: Optional[float]
) -> _Decision:
    if near and figure.value:
        value = abs(figure.value)
        start = choices.nearest(lambda f: _off(value * f / near))
        if start is not None:
            return _Decision(start, True)
        ratios = [
            value * float(choices.factor(i)) / near
            for i in range(len(choices.after) + 1)
        ]
        usual = ratios[choices.usual]
        if _off(usual) >= _TOO_FAR and any(
            abs(math.log(r)) < abs(math.log(usual)) for r in ratios
        ):
            return _Decision(choices.usual, False)  # wrong for another reason
    return _Decision(choices.usual, len(choices.allowed) == 1 or near is None)


def _count_before(
    period: Period, older: Iterable[list[ShareFigure]], splits: Sequence[Split]
) -> Optional[float]:
    """The shares of the period before the newest one, which was filed too early for a
    split that came around the filing of the newest."""
    for figures in older:
        for figure in sorted(figures, key=_order):
            if figure.kind is not ShareLine.WHOLE_COUNT or not figure.value:
                break
            if period.end - figure.period.end >= _FILED_WITHIN:
                choices = _Choices.of(figure, splits)
                return abs(figure.value) * float(choices.factor(choices.usual))
    return None


def _count_near(end: date, counts: list[tuple[date, float]]) -> Optional[float]:
    if not counts:
        return None
    day, count = min(counts, key=lambda c: abs(c[0] - end))
    return count if abs(day - end) <= timedelta(days=200) else None


def _of_eps(
    figure: ShareFigure,
    choices: _Choices,
    count: Optional[float],
    profit: Optional[float],
) -> Optional[_Decision]:
    """Profit divided by the profit per share is the number of shares it counts."""
    if not count or not profit or profit * figure.value <= 0:
        return None
    rate = abs(figure.value)
    text = repr(rate)
    places = len(text.split(".")[1]) if "." in text and "e" not in text else 2
    half = 0.5 * 10 ** -max(2, places)
    low = abs(profit) / (rate + half) / count
    high = abs(profit) / (rate - half) / count if rate > half else math.inf

    def off(factor: float) -> float:
        if high is not math.inf and low * factor <= 1 <= high * factor:
            return 0.0
        ends = [low * factor] + ([high * factor] if high is not math.inf else [])
        return min(map(_off, ends))

    start = choices.nearest(off)
    if start is not None:
        return _Decision(start, True)
    return _Decision(choices.usual, len(choices.allowed) == 1 and not figure.calculated)


def _like_others(
    figure: ShareFigure,
    choices: _Choices,
    decided: list[tuple[ShareFigure, _Choices, _Decision]],
) -> _Decision:
    """All figures one filing gives for a period count the same shares."""
    sure = [(f, d) for f, _, d in decided if d.sure]
    for other, decision in sure:
        if other.filing and other.filing == figure.filing:
            return decision
    if len(choices.allowed) == 1:
        return _Decision(choices.usual, True)
    for _, decision in sure:
        if decision.start in choices.allowed:
            return decision
    return _Decision(choices.usual, False)


def _adjusted(figure: ShareFigure, choices: _Choices, decision: _Decision) -> Adjusted:
    if not decision.sure:
        return Adjusted(figure.value, Fraction(1), SplitStatus.REVIEW, ())
    splits = choices.after[decision.start :]
    factor = _factor(splits)
    if factor == 1:
        return Adjusted(figure.value, factor, SplitStatus.NOT_NEEDED, ())
    if figure.kind.per_share:
        value = round(figure.value / float(factor), 6)
    else:
        value = round(figure.value * float(factor))
    return Adjusted(value, factor, SplitStatus.ADJUSTED, splits)


def _redo_fourth_quarters(
    by_period: Mapping[Period, list[ShareFigure]], found: dict[Hashable, Adjusted]
) -> None:
    """A dividend of the fourth quarter is the year less three quarters. When those are on
    different bases, it is worked out again from the adjusted figures."""
    at = {
        (f.line, p.year, p.quarter): f
        for p, figures in by_period.items()
        for f in figures
        if f.kind is ShareLine.PER_SHARE
    }
    for (line, year, quarter), figure in at.items():
        if quarter != 4 or not figure.calculated:
            continue
        inputs = [at.get((line, year, q)) for q in range(4)]
        parts = [found.get(f.key) for f in inputs if f is not None]
        known = [p for p in parts if p and p.status is not SplitStatus.REVIEW]
        if len(known) < 4 or len({p.factor for p in known}) == 1:
            continue
        whole, *quarters = known
        value = round(whole.value - sum(q.value for q in quarters), 6)
        found[figure.key] = Adjusted(
            value, whole.factor, SplitStatus.ADJUSTED, known[1].splits
        )
