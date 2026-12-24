"""Which note lines make up a statement line (D-204, income statement D-215).

A balance sheet shows one line ("Property, plant, and equipment, net"); the note
behind it lists the parts (gross cost, accumulated depreciation). Filings do not
link the parts to the line in their calculation linkbase, so the parts are found
by the arithmetic: the note lines whose values, added or taken off, give the
statement line - at every date the note reports, with the same signs. Pure: no I/O.
"""

from __future__ import annotations

import re
from itertools import combinations, product
from typing import Any, Hashable, Iterator, Mapping, Optional, Sequence, TypeVar

__all__ = [
    "MAX_CANDIDATES",
    "Part",
    "decompose",
    "is_income_result",
    "is_reconciliation_concept",
    "is_schedule_concept",
    "latest_reported_period",
    "reconcile_at_dates",
    "reconcile_components",
]

K = TypeVar("K", bound=Hashable)
D = TypeVar("D", bound=Hashable)

MAX_CANDIDATES = 12
_MAX_ENDED = 4  # zero parts tried on top of a match

# Lines that add up to a total without being its parts: maturity schedules
# (payments due by year, future amortization), and the discount that takes the
# schedule back to the liability. Matched on the concept's local name.
_SCHEDULE = re.compile(
    r"PaymentsDue|Maturit|DueIn|DueAfter|DueNext|DueYear|"
    r"AmortizationExpense(?:Year|Next|After|Remainder|Rolling)|"
    r"ExpectedAmortization|FutureAmortization|UndiscountedExcessAmount|"
    r"ImputedInterest|LiabilityPaymentsDue|RemainderOfFiscalYear|"
    r"(?:Year|Years)(?:One|Two|Three|Four|Five|Six)|AfterYear|ThereAfter|Thereafter"
)


def is_schedule_concept(concept: str) -> bool:
    """True for a line of a maturity or amortization schedule, never a part."""
    return bool(_SCHEDULE.search(str(concept).split(":")[-1]))


# A table that walks from the statutory tax to the tax charged adds up to the tax
# line, but its rows explain the rate; they are not parts of the tax.
_RECONCILIATION = re.compile(r"Reconciliation|EffectiveIncomeTaxRate|ProForma")

# Results of the statement itself (revenue less costs); a note that adds up to one
# of them restates the statement and is not a breakdown of the line.
_RESULT = re.compile(
    r"^(?:GrossProfit|OperatingIncomeLoss|CostsAndExpenses|ProfitLoss|"
    r"NetIncomeLoss\w*|ComprehensiveIncome\w*)$"
)


def is_reconciliation_concept(concept: str) -> bool:
    """True for a row of a tax rate (or pro forma) reconciliation, never a part."""
    return bool(_RECONCILIATION.search(str(concept).split(":")[-1]))


def is_income_result(concept: str) -> bool:
    """True for an income statement result that the statement itself derives."""
    return bool(_RESULT.match(str(concept).split(":")[-1]))


def latest_reported_period(
    line: Mapping[D, float], parts: Mapping[K, Mapping[D, float]]
) -> dict[D, float]:
    """``line`` without the periods for which a note gives fewer than two parts.

    An income line has several periods ending on one day (a quarter and the year to
    date); the note may report only some of them. Keys are ``(end, start)``. Empty
    when the note says nothing about the line's latest end date: an old split is not
    attached to a new value.
    """
    kept = {
        k: v for k, v in line.items() if sum(1 for p in parts.values() if k in p) >= 2
    }
    if not kept or max(kept)[0] != max(line)[0]:  # type: ignore[index,type-var]
        return {}
    return kept


def _tolerance(total: float) -> float:
    return max(1.0, abs(total) * 1e-6)


def _sides(line: Optional[str], part: Optional[str]) -> tuple[int, ...]:
    """The signs a part may take: the XBRL balance of line and part says it (an
    expense is taken off income, a credit adds to a credit); both when unknown."""
    if not line or not part:
        return (1, -1)
    return (1,) if line == part else (-1,)


def _matches(
    total: float,
    candidates: Sequence[tuple[K, float]],
    signs_of: Optional[Mapping[K, tuple[int, ...]]] = None,
) -> Iterator[list[tuple[K, int]]]:
    """Every set of at least two candidates that adds up to ``total``, smallest first."""
    items = [(k, float(v)) for k, v in candidates if v][:MAX_CANDIDATES]
    tolerance = _tolerance(total)
    for size in range(2, len(items) + 1):
        for combo in combinations(items, size):
            allowed = [(signs_of or {}).get(k, (1, -1)) for k, _ in combo]
            for signs in product(*allowed):
                got = sum(s * v for s, (_, v) in zip(signs, combo, strict=True))
                if abs(got - total) <= tolerance:
                    yield [(k, s) for s, (k, _) in zip(signs, combo, strict=True)]


def reconcile_components(
    total: float, candidates: Sequence[tuple[K, float]]
) -> Optional[list[tuple[K, int]]]:
    """The smallest set of at least two candidates that adds up to ``total``.

    Each candidate counts plus or minus (accumulated depreciation is reported
    positive and taken off); the result pairs each part with its sign. ``None``
    when no set of two or more reconciles, so a note line that merely sits next
    to the statement line is never taken.
    """
    return next(_matches(total, candidates), None)


def _confirmations(
    match: Sequence[tuple[K, int]],
    day: D,
    line: Mapping[D, float],
    parts: Mapping[K, Mapping[D, float]],
) -> int:
    """Dates (``day`` included) at which ``match`` gives ``line``; 0 when one disagrees."""
    confirmed = 1
    for other, total in line.items():
        if other == day or not all(other in parts[k] for k, _ in match):
            continue
        got = sum(s * parts[k][other] for k, s in match)
        if abs(got - total) > _tolerance(total):
            return 0
        confirmed += 1
    return confirmed


def _signed_sets(
    keys: Sequence[K], signs_of: Optional[Mapping[K, tuple[int, ...]]]
) -> Iterator[list[tuple[K, int]]]:
    """Every non-empty set of ``keys`` with every sign each may take, smallest first."""
    for size in range(1, len(keys) + 1):
        for combo in combinations(keys, size):
            allowed = [(signs_of or {}).get(k, (1, -1)) for k in combo]
            for signs in product(*allowed):
                yield list(zip(combo, signs, strict=True))


def _is_part_of_whole(
    match: Sequence[tuple[K, int]],
    kinds: Mapping[K, Optional[str]],
    side: Optional[str],
) -> bool:
    """True when ``match`` reads "line = a total less the other lines" (D-284).

    Cash = cash and securities - restricted cash - securities adds up, but cash is one
    of the parts there, not the whole. What is taken off is then of the line's own kind
    (all assets); accumulated depreciation or a discount is of the other kind. One line
    taken off can be a usual pair (total debt less its current portion).

    Accumulated amortization = gross - net is the same equation from the other side: two
    lines of the kind the line is not, one added and one taken off (D-301).
    """
    other = {
        sign
        for key, sign in match
        if side is not None and kinds.get(key) not in (None, side)
    }
    if len(other) == 2:
        return True
    taken_off = [k for k, sign in match if sign < 0]
    return (
        side is not None
        and len(taken_off) >= 2
        and len(match) - len(taken_off) == 1
        and all(kinds.get(k) == side for k in taken_off)
    )


def reconcile_at_dates(
    line: Mapping[D, float],
    parts: Mapping[K, Mapping[D, float]],
    min_dates: int = 1,
    signs_of: Optional[Mapping[K, tuple[int, ...]]] = None,
    kinds: Optional[Mapping[K, Optional[str]]] = None,
    side: Optional[str] = None,
    late: frozenset[K] = frozenset(),
) -> Optional[list[tuple[K, int]]]:
    """Parts and signs that give ``line`` at its latest date and at every other
    date where the line and all those parts are reported. A set that adds up at the
    latest date by coincidence and at no other is passed over for the next one.
    Schedule lines are never parts. ``None`` when nothing reconciles, or when fewer
    than ``min_dates`` dates confirm it.

    A part reported as zero at the latest date is found by the other dates: it is
    added when only with it an earlier date adds up too (D-270).

    In a table of many lines a few of them can give the latest total by chance. Of all
    sets the one that the most dates confirm is taken, then the smallest (D-340).

    A *late* line counts only when the line does not add up without it: it is added to
    at least two others, and it is never taken off (D-340).

    With ``kinds`` (the XBRL balance per part) and ``side``, the line's own, a set that
    makes the line a part of one of its "parts" is passed over (D-284)."""
    if late:
        usual = {k: v for k, v in parts.items() if k not in late}
        found = reconcile_at_dates(line, usual, min_dates, signs_of, kinds, side)
        if found or not line:
            return found
        for key in parts.keys() & late:
            total = {
                day: value - parts[key][day]
                for day, value in line.items()
                if day in parts[key]
            }
            if max(line) not in total:  # type: ignore[type-var]
                continue
            rest = reconcile_at_dates(total, usual, min_dates, signs_of, kinds, side)
            if rest and all(sign > 0 for _, sign in rest):
                return [(key, 1), *rest]
        return None
    if not line:
        return None
    day = max(line)  # type: ignore[type-var]
    candidates = [
        (k, values[day])
        for k, values in parts.items()
        if day in values and not is_schedule_concept(str(k))
    ]
    listed = [k for k, _ in candidates]
    most = sum(1 for d in line if sum(1 for k in listed if d in parts[k]) >= 2)
    best: Optional[list[tuple[K, int]]] = None
    confirmed = max(1, min_dates) - 1
    matches = []
    for match in _matches(line[day], candidates, signs_of):
        if _is_part_of_whole(match, kinds or {}, side):
            continue
        matches.append(match)
        dates = _confirmations(match, day, line, parts)
        if dates > confirmed:
            best, confirmed = match, dates
            if confirmed >= most:
                return best
    ended = [k for k, v in candidates if not v][:_MAX_ENDED]
    confirmed = max(1, confirmed)
    for match in matches if ended and len(line) > 1 else []:
        for more in _signed_sets(ended, signs_of):
            dates = _confirmations(match + more, day, line, parts)
            if dates > confirmed and dates >= min_dates:
                best, confirmed = match + more, dates
                if confirmed >= most:
                    return best
    return best


Part = tuple  # (key, sign, [sub-parts])


def _part_keys(items: list[Part]) -> set:
    out: set = set()
    for key, _, more in items:
        out.add(key)
        out |= _part_keys(more)
    return out


def decompose(
    line: Mapping[D, float],
    parts: Mapping[K, Mapping[D, float]],
    min_dates: int = 1,
    balances: Optional[Mapping[K, Optional[str]]] = None,
    side: Optional[str] = None,
    kinds: Optional[Mapping[K, Optional[str]]] = None,
    late: frozenset[K] = frozenset(),
) -> list[Part]:
    """The parts of ``line``, each broken down in turn from the lines left over.

    PP&E net = gross - accumulated depreciation, and gross = land + buildings +
    ...: the smallest set that reconciles is taken first, so the gross line is
    a part of net and the types are parts of gross. Empty when nothing adds up.

    ``balances`` (``debit`` / ``credit`` per part) with ``side``, the line's own,
    fixes the sign of each part. Without it an equation can be read backwards:
    federal tax = total tax - state tax. ``kinds`` holds the same balances where they
    do not fix the sign: a balance sheet line takes off lines of either kind.
    """
    signs_of = (
        {k: _sides(side, balances.get(k)) for k in parts}
        if balances is not None
        else None
    )
    match = reconcile_at_dates(line, parts, min_dates, signs_of, kinds, side, late)
    if not match:
        return []
    left = {k: v for k, v in parts.items() if k not in {key for key, _ in match}}
    out: list[Part] = []
    for key, sign in match:
        own = (balances or kinds or {}).get(key)
        subs = (
            decompose(parts[key], left, min_dates, balances, own, kinds, late)
            if len(left) >= 2
            else []
        )
        used = _part_keys(subs)
        left = {k: v for k, v in left.items() if k not in used}
        out.append((key, sign, subs))
    return out


def note_parent(calculations: Any) -> Optional[str]:
    """The line a note line was proven to be a part of (D-215), else None."""
    if not isinstance(calculations, Mapping):
        return None
    for parent in calculations.get("summation_parents") or []:
        if isinstance(parent, Mapping) and parent.get("source") == "note_components":
            return parent.get("concept")
    return None
