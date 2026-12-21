"""What the figures of one period say about its lines (D-244).

Each check is an identity every income statement, balance sheet or cash flow statement
keeps. A line that fills a place in one is proven to be that metric, whatever its tag.
Only figures the company filed may be passed in: a figure we computed from the others
would prove itself.

Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from itertools import combinations
from typing import Any, NamedTuple

from gotham.domain.concepts.line_match import tag_key

__all__ = [
    "Entry",
    "Period",
    "by_kind",
    "impossible",
    "is_parked",
    "is_under",
    "proofs",
    "same",
]


class Entry(NamedTuple):
    """One line in one period."""

    line_id: str
    statement: str
    concept: str
    label: str
    path: str
    value: float

    @property
    def words(self) -> str:
        tag = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", self.concept.split(":")[-1])
        return f"{self.label} {tag}"


class Period(NamedTuple):
    entries: Sequence[Entry]
    #: metric key -> the lines that may be it, best first
    candidates: Callable[[str], list[Entry]]


Proof = tuple[str, str]  # metric key, line_id

_NOT_MONEY = re.compile(
    r"per share|per ads|per unit|number of|shares? outstanding|weighted|percent|\brate\b",
    re.I,
)
_COST = re.compile(r"cost|expense|benefits|losses|charges|deduction", re.I)
_NOT_A_COST = re.compile(
    r"before|net of interest expense|net income|operating income", re.I
)
_BETWEEN_TAX_AND_PROFIT = re.compile(r"equity method|discontinued|affiliate", re.I)
_MINORITY = re.compile(r"noncontrolling|minority", re.I)
_MEZZANINE = re.compile(r"redeemable|temporary equity|mezzanine", re.I)
_AFTER_TAX = re.compile(
    r"IncomeLossFromContinuingOperations(IncludingPortionAttributable\w*)?$"
)


def same(a: float, b: float) -> bool:
    """One figure, give or take what a later filing rounds differently."""
    size = max(abs(a), abs(b))
    return abs(a - b) <= max(1.0 if size > 1000 else 0.006, 0.0005 * size)


def _rounding(*figures: float) -> float:
    """How far a sum of these may be off: a filing in millions rounds each of them."""
    unit = 1.0
    for figure in figures:
        for step in (1e3, 1e5, 1e6):
            if figure and figure % step == 0 and step > unit:
                unit = step
    return 2 * unit


def _equal(total: float, *parts: float) -> bool:
    """``total`` is the sum of ``parts`` but for rounding."""
    slack = min(_rounding(total, *parts), 0.002 * max(abs(total), 1.0))
    return abs(total - sum(parts)) <= slack


def is_under(child: Entry, parent: Entry) -> bool:
    return bool(parent.path) and child.path.startswith(f"{parent.path}.")


def _money(period: Period, statement: str) -> list[Entry]:
    return [
        e
        for e in period.entries
        if e.statement == statement
        and abs(e.value) > 1000
        and not _NOT_MONEY.search(e.words)
    ]


def _parts(total: Entry, lines: Iterable[Entry]) -> list[Entry]:
    depth = total.path.count(".") + 1
    return [
        e
        for e in lines
        if e.value and is_under(e, total) and e.path.count(".") == depth
    ]


def _adds_up(total: Entry, lines: Iterable[Entry]) -> bool:
    parts = [p.value for p in _parts(total, lines)]
    return len(parts) > 1 and _equal(total.value, *parts)


_PRODUCTS = re.compile(r"\b(products?|goods|merchandise|equipment)\b", re.I)
_SERVICES = re.compile(r"\bservices?\b", re.I)
_ANY_COST = re.compile(r"\bcosts?\b", re.I)
_PARKED = frozenset({"404", "555"})


def is_parked(path: str) -> bool:
    """The line has no place on the statement, so its label may not be the filing's."""
    return path in _PARKED


def by_kind(entries: Sequence[Entry], period: Period) -> tuple[list[Entry], bool]:
    """The cost of products and the cost of services, when the two are the whole cost.

    The names alone do not show it: a company may call its total "cost of products". So
    the second answer says whether the total above adds up with both lines in it.
    """
    products = [
        e
        for e in entries
        if _PRODUCTS.search(e.label) and not _SERVICES.search(e.label)
    ]
    services = [
        e
        for e in entries
        if _SERVICES.search(e.label) and not _PRODUCTS.search(e.label)
    ]
    for one in products:
        for other in services:
            above = one.path.rpartition(".")[0]
            if not above or above != other.path.rpartition(".")[0]:
                continue
            beside = [
                e
                for e in period.entries
                if e.statement == one.statement
                and e.path.rpartition(".")[0] == above
                and e.value
            ]
            if any(
                _ANY_COST.search(e.label) for e in beside if e not in (one, other)
            ) or not (one.value > 0 and other.value > 0):
                continue
            total = any(
                e.path == above
                and e.statement == one.statement
                and _equal(abs(e.value), *(abs(b.value) for b in beside))
                for e in period.entries
            )
            return [one, other], total
    return [], False


def _margin(period: Period) -> Iterable[Proof]:
    """Revenue - cost = gross profit, operating or pre-tax income."""
    money = _money(period, "income")
    costs = [
        e
        for e in money
        if e.path.count(".") <= 2
        and _COST.search(e.words)
        and not _NOT_A_COST.search(e.label)
    ]
    revenues = [e for e in period.candidates("revenue") if e.value > 0]
    for gross in period.candidates("gross_profit"):
        for cost in costs:
            for revenue in revenues:
                if _equal(revenue.value, abs(cost.value), gross.value):
                    yield "revenue", revenue.line_id
                    yield "cost_of_revenue", cost.line_id
                    yield "gross_profit", gross.line_id
    for key in ("operating_income", "pretax_income"):
        for income in period.candidates(key):
            for revenue in revenues:
                if any(
                    _equal(revenue.value, income.value, *group)
                    for group in _cost_groups(costs)
                ):
                    yield "revenue", revenue.line_id
                    yield key, income.line_id


def _cost_groups(costs: list[Entry]) -> Iterable[tuple[float, ...]]:
    """The costs that may stand between revenue and an income: one total, two lines, or
    the lines from the first one down. Every other combination would hit by chance."""
    for cost in costs:
        yield (abs(cost.value),)
    for one, other in combinations(costs, 2):
        if not is_under(one, other) and not is_under(other, one):
            yield abs(one.value), abs(other.value)
    top = [c for c in costs if not any(is_under(c, o) for o in costs if o is not c)]
    top.sort(key=lambda c: c.path)
    for last in range(3, len(top) + 1):
        yield tuple(abs(c.value) for c in top[:last])


def _revenue_parts(period: Period) -> Iterable[Proof]:
    """Revenue is the sum of what stands under it, or of a bank's two incomes."""
    money = _money(period, "income")
    revenues = period.candidates("revenue")
    for revenue in revenues:
        others = [e for e in revenues if e is not revenue]
        if _adds_up(revenue, money) and not any(is_under(revenue, o) for o in others):
            yield "revenue", revenue.line_id
        for interest in period.candidates("net_interest_income"):
            for other in period.candidates("non_interest_income"):
                if _equal(revenue.value, interest.value, other.value):
                    yield "revenue", revenue.line_id
                    yield "net_interest_income", interest.line_id
                    yield "non_interest_income", other.line_id


def _operating_costs(period: Period) -> Iterable[Proof]:
    """Gross profit - operating expenses = operating income."""
    for gross in period.candidates("gross_profit"):
        for income in period.candidates("operating_income"):
            for costs in period.candidates("operating_expenses"):
                if _equal(gross.value, abs(costs.value), income.value):
                    yield "operating_expenses", costs.line_id
                    yield "operating_income", income.line_id
                    yield "gross_profit", gross.line_id


def _tax(period: Period) -> Iterable[Proof]:
    """Pre-tax income - tax = profit, with at most one line between them."""
    money = _money(period, "income")
    between = [0.0]
    between += [e.value for e in money if _BETWEEN_TAX_AND_PROFIT.search(e.words)]
    net = period.candidates("net_income")
    after = [*net, *(e for e in money if _AFTER_TAX.search(e.concept))]
    for pretax in period.candidates("pretax_income"):
        for tax in period.candidates("income_tax"):
            for profit in after:
                if any(
                    _equal(pretax.value, tax.value, profit.value, -x) for x in between
                ):
                    yield "pretax_income", pretax.line_id
                    yield "income_tax", tax.line_id
                    if profit in net:
                        yield "net_income", profit.line_id


def _per_share(period: Period) -> Iterable[Proof]:
    """Profit / average shares = earnings per share."""
    for side in ("basic", "diluted"):
        for eps in period.candidates(f"eps_{side}"):
            for shares in period.candidates(f"shares_{side}"):
                if not shares.value:
                    continue
                for profit in period.candidates("net_income"):
                    each = profit.value / shares.value
                    slack = max(0.0051, 0.004 * abs(eps.value))
                    if any(abs(each / k - eps.value) <= slack for k in (1, 1e3, 1e6)):
                        yield f"eps_{side}", eps.line_id
                        yield f"shares_{side}", shares.line_id
                        yield "net_income", profit.line_id


def _minority(period: Period) -> Iterable[Proof]:
    """The whole profit - the minority's part = the parent's profit."""
    shares = [
        e.value
        for e in _money(period, "income")
        if _MINORITY.search(e.words) and "NetIncomeLossAttributable" in e.concept
    ]
    net = period.candidates("net_income")
    for parent in net[:1]:
        for whole in net[1:]:
            if any(_equal(whole.value, x, parent.value) for x in shares):
                yield "net_income", parent.line_id


def _balance(period: Period) -> Iterable[Proof]:
    """Assets = liabilities + equity."""
    sheet = [e for e in period.entries if e.statement == "balancesheet"]
    beside = [0.0]
    beside += [
        e.value
        for e in sheet
        if _MEZZANINE.search(e.words) or _MINORITY.search(e.words)
    ]
    for assets in period.candidates("total_assets"):
        for both in period.candidates("liabilities_and_stockholders_equity"):
            if _equal(assets.value, both.value):
                yield "total_assets", assets.line_id
                yield "liabilities_and_stockholders_equity", both.line_id
        for debts in period.candidates("total_liabilities"):
            for equity in period.candidates("stockholders_equity"):
                if any(
                    _equal(assets.value, debts.value, equity.value, x) for x in beside
                ):
                    yield "total_liabilities", debts.line_id
                    yield "stockholders_equity", equity.line_id
    for key in ("current_assets", "current_liabilities"):
        for total in period.candidates(key):
            if _adds_up(total, sheet):
                yield key, total.line_id


def _cash(period: Period) -> Iterable[Proof]:
    """The three cash flows add up to the change in cash."""

    def lines(pattern: str) -> list[float]:
        return [
            e.value
            for e in period.entries
            if e.statement == "cashflow" and re.search(pattern, e.concept)
        ]

    investing = lines("InvestingActivities") or [0.0]
    financing = lines("FinancingActivities") or [0.0]
    change = lines("PeriodIncreaseDecrease|IncreaseDecreaseInCash")
    beside = [0.0, *lines("EffectOfExchangeRate"), *lines("DiscontinuedOperations")]
    for operating in period.candidates("operating_cash_flow"):
        if any(
            _equal(c, operating.value, i, f, x)
            for i in investing
            for f in financing
            for x in beside
            for c in change
        ):
            yield "operating_cash_flow", operating.line_id


_CHECKS = (
    _margin,
    _revenue_parts,
    _operating_costs,
    _tax,
    _per_share,
    _minority,
    _balance,
    _cash,
)


def proofs(period: Period) -> dict[str, dict[str, int]]:
    """``{metric: {line_id: how many checks hold}}`` for one period."""
    found: dict[str, dict[str, int]] = {}
    for check in _CHECKS:
        # a set would come in another order in every run
        for key, line_id in dict.fromkeys(check(period)):
            lines: dict[str, Any] = found.setdefault(key, {})
            lines[line_id] = lines.get(line_id, 0) + 1
    return found


#: no total is smaller than these parts of it
_PARTS_OF = {
    "revenue": ("gross_profit", "net_interest_income", "non_interest_income"),
}


_WHOLE = re.compile(
    r":(ProfitLoss|NetIncome|Equity|StockholdersEquityIncludingPortion\w*)$"
)
_MINORITY_PART = {
    "net_income": re.compile(
        r"(NetIncomeLoss|ProfitLoss)AttributableTo\w*Non[cC]ontrollingInterests?$"
    ),
    "stockholders_equity": re.compile(r":(MinorityInterest|NoncontrollingInterests)$"),
}
_FOR_COMMON = re.compile(r"AvailableToCommon|OrdinaryShareholders")
_PREFERRED = re.compile(r"preferred.*dividend|dividend.*preferred", re.I)


def _other_scope(key: str, entry: Entry, period: Period) -> bool:
    """The filing shows that this line counts more, or less, than the parent's part."""
    if key not in _MINORITY_PART:
        return False
    others = [
        e
        for e in period.entries
        if e.statement == entry.statement and e.line_id != entry.line_id and e.value
    ]
    if _WHOLE.search(entry.concept):
        return any(_MINORITY_PART[key].search(e.concept) for e in others)
    if not _FOR_COMMON.search(entry.concept):
        return False
    dividends = [
        abs(e.value)
        for e in others
        if _PREFERRED.search(e.words) and not _NOT_MONEY.search(e.words)
    ]
    return any(
        _equal(e.value, entry.value, d) and not same(e.value, entry.value)
        for d in dividends
        for e in others
    )


_NET_INTEREST = re.compile(r"InterestIncomeExpense\w*Net$")


def _interest_earned(key: str, entry: Entry, period: Period) -> bool:
    """Income and expense in one line: an expense only when it is negative and alone."""
    if key != "interest_expense" or not _NET_INTEREST.search(entry.concept):
        return False
    return entry.value > 0 or any(
        e.value and not _NET_INTEREST.search(e.concept) for e in period.candidates(key)
    )


def _gross_beside_net(key: str, entry: Entry, period: Period) -> bool:
    """Revenue before interest expense, or with tax held for the state, next to the net."""
    if key != "revenue":
        return False
    tag = tag_key(entry.concept)
    smaller = {
        tag_key(e.concept): e.value
        for e in period.candidates(key)
        if 0 < e.value < entry.value
    }
    if tag == "revenuefromcontractwithcustomerincludingassessedtax":
        return "revenuefromcontractwithcustomerexcludingassessedtax" in smaller
    net = smaller.get("revenuesnetofinterestexpense")
    return (
        tag == "revenues"
        and net is not None
        and any(
            same(entry.value - net, abs(e.value))
            for e in period.candidates("interest_expense")
        )
    )


def _costs_beside_claims(key: str, entry: Entry, period: Period) -> bool:
    """An insurer's cost of products next to larger claims: only a part of its cost."""
    return key == "cost_of_revenue" and any(
        abs(e.value) > abs(entry.value)
        for e in period.candidates("policyholder_benefits")
    )


def impossible(key: str, entry: Entry, period: Period) -> bool:
    """The other lines of the period rule this one out."""
    if (
        _other_scope(key, entry, period)
        or _interest_earned(key, entry, period)
        or _costs_beside_claims(key, entry, period)
        or _gross_beside_net(key, entry, period)
    ):
        return True
    return any(
        entry.value < part.value and not same(entry.value, part.value)
        for other in _PARTS_OF.get(key, ())
        for part in period.candidates(other)
        if part.line_id != entry.line_id
    )
