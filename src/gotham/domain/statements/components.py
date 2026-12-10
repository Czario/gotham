"""Which note lines make up a statement line (D-204).

A balance sheet shows one line ("Property, plant, and equipment, net"); the note
behind it lists the parts (gross cost, accumulated depreciation). Filings do not
link the parts to the line in their calculation linkbase, so the parts are found
by the arithmetic: the note lines whose values, added or taken off, give the
statement line - at every date the note reports, with the same signs. Pure: no I/O.
"""

from __future__ import annotations

import re
from itertools import combinations, product
from typing import Hashable, Mapping, Optional, Sequence, TypeVar

__all__ = [
    "MAX_CANDIDATES",
    "Part",
    "decompose",
    "is_schedule_concept",
    "reconcile_at_dates",
    "reconcile_components",
]

K = TypeVar("K", bound=Hashable)
D = TypeVar("D", bound=Hashable)

MAX_CANDIDATES = 12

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


def _tolerance(total: float) -> float:
    return max(1.0, abs(total) * 1e-6)


def reconcile_components(
    total: float, candidates: Sequence[tuple[K, float]]
) -> Optional[list[tuple[K, int]]]:
    """The smallest set of at least two candidates that adds up to ``total``.

    Each candidate counts plus or minus (accumulated depreciation is reported
    positive and taken off); the result pairs each part with its sign. ``None``
    when no set of two or more reconciles, so a note line that merely sits next
    to the statement line is never taken.
    """
    items = [(k, float(v)) for k, v in candidates if v][:MAX_CANDIDATES]
    tolerance = _tolerance(total)
    for size in range(2, len(items) + 1):
        for combo in combinations(items, size):
            for signs in product((1, -1), repeat=size):
                got = sum(s * v for s, (_, v) in zip(signs, combo, strict=True))
                if abs(got - total) <= tolerance:
                    return [(k, s) for s, (k, _) in zip(signs, combo, strict=True)]
    return None


def reconcile_at_dates(
    line: Mapping[D, float], parts: Mapping[K, Mapping[D, float]]
) -> Optional[list[tuple[K, int]]]:
    """Parts and signs that give ``line`` at its latest date and at every other
    date where the line and all those parts are reported. Schedule lines are
    never parts. ``None`` when nothing reconciles or another date disagrees."""
    if not line:
        return None
    day = max(line)  # type: ignore[type-var]
    candidates = [
        (k, values[day])
        for k, values in parts.items()
        if day in values and not is_schedule_concept(str(k))
    ]
    match = reconcile_components(line[day], candidates)
    if not match:
        return None
    for other, total in line.items():
        if other == day:
            continue
        if not all(other in parts[k] for k, _ in match):
            continue
        got = sum(s * parts[k][other] for k, s in match)
        if abs(got - total) > _tolerance(total):
            return None
    return match


Part = tuple  # (key, sign, [sub-parts])


def _part_keys(items: list[Part]) -> set:
    out: set = set()
    for key, _, more in items:
        out.add(key)
        out |= _part_keys(more)
    return out


def decompose(
    line: Mapping[D, float], parts: Mapping[K, Mapping[D, float]]
) -> list[Part]:
    """The parts of ``line``, each broken down in turn from the lines left over.

    PP&E net = gross - accumulated depreciation, and gross = land + buildings +
    ...: the smallest set that reconciles is taken first, so the gross line is
    a part of net and the types are parts of gross. Empty when nothing adds up.
    """
    match = reconcile_at_dates(line, parts)
    if not match:
        return []
    left = {k: v for k, v in parts.items() if k not in {key for key, _ in match}}
    out: list[Part] = []
    for key, sign in match:
        subs = decompose(parts[key], left) if len(left) >= 2 else []
        used = _part_keys(subs)
        left = {k: v for k, v in left.items() if k not in used}
        out.append((key, sign, subs))
    return out
