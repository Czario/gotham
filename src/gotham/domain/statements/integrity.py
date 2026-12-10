"""Income statement checks across a company's whole history (D-185).

The load checks one filing at a time. These checks read the stored figures of every
period at once and catch what only shows across periods: the four quarters not adding
to the year, a Q4 or a net income line missing, EPS that does not match net income over
shares, a line present in the quarters but absent from the annual figures.

Pure rules, no I/O: the caller passes the stored values.

``blocking`` findings mean a figure is wrong or missing in a way a reader would be
misled by; ``warning`` findings are likely data problems worth a look.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Sequence

from gotham.domain.statements.concept_kind import ConceptKind, classify

__all__ = ["Finding", "PeriodValues", "check_income_statement", "summarize"]

# (fiscal_year, quarter) -> {local concept name -> value}; the quarter is None for annual
PeriodValues = Mapping[tuple[int, Optional[int]], Mapping[str, float]]

BLOCKING = "blocking"
WARNING = "warning"

_REVENUE = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
)
_COST = ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold")
_GROSS = ("GrossProfit",)
_OPEX = ("OperatingExpenses", "CostsAndExpenses")
_OPERATING_INCOME = ("OperatingIncomeLoss",)
_PRETAX_PREFIX = "IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
_TAX = ("IncomeTaxExpenseBenefit",)
_PROFIT = ("ProfitLoss",)
_ATTRIBUTABLE = ("NetIncomeLoss",)
_NCI = ("NetIncomeLossAttributableToNoncontrollingInterest",)
_EPS_BASIC = ("EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted")
_SHARES_BASIC = (
    "WeightedAverageNumberOfSharesOutstandingBasic",
    "WeightedAverageNumberOfSharesOutstandingBasicAndDiluted",
)
# lines that make "net income = pretax - tax" not hold, so the check is skipped
_BREAKS_NET_INCOME_IDENTITY = ("Discontinued", "EquityMethod", "Extraordinary")


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    period: str
    message: str


def _label(fy: int, q: Optional[int]) -> str:
    return f"FY{fy}" if q is None else f"FY{fy} Q{q}"


def _pick(values: Mapping[str, float], names: Iterable[str]) -> Optional[float]:
    for name in names:
        if isinstance(values.get(name), (int, float)):
            return float(values[name])
    return None


def _pretax(values: Mapping[str, float]) -> Optional[float]:
    for name, val in values.items():
        if name.startswith(_PRETAX_PREFIX) and isinstance(val, (int, float)):
            return float(val)
    return None


def _net_income(values: Mapping[str, float]) -> Optional[float]:
    attributable = _pick(values, _ATTRIBUTABLE)
    return attributable if attributable is not None else _pick(values, _PROFIT)


def _tolerance(*amounts: float) -> float:
    """Rounding room: filings round to thousands or millions, so allow a little."""
    return max(2_000.0, 2e-4 * max((abs(a) for a in amounts), default=0.0))


def _identity(
    out: list[Finding],
    code: str,
    period: str,
    what: str,
    left: float,
    right: float,
    severity: str = BLOCKING,
) -> None:
    if abs(left - right) > _tolerance(left, right):
        out.append(
            Finding(code, severity, period, f"{what}: {left:,.0f} vs {right:,.0f}")
        )


def _check_non_operating(
    out: list[Finding],
    period: str,
    v: Mapping[str, float],
    lines: Sequence[str],
    op_income: Optional[float],
    pretax: Optional[float],
) -> None:
    """Pretax = operating income + the lines between them (a line missing counts 0).

    A filing may list a line that another line already includes (interest expense
    inside other income), which leaves a gap of exactly minus that line: not a
    finding. A line with the wrong sign leaves twice the line, which is.
    """
    if op_income is None or pretax is None or not lines:
        return
    amounts = {n: float(v[n]) for n in lines if isinstance(v.get(n), (int, float))}
    gap = pretax - (op_income + sum(amounts.values()))
    if abs(gap) <= _tolerance(pretax, op_income):
        return
    if any(abs(gap + a) <= _tolerance(a, gap) for a in amounts.values()):
        return
    out.append(
        Finding(
            "pretax_components",
            WARNING,
            period,
            f"operating income + non-operating lines ({', '.join(amounts) or 'none'}) "
            f"is off from income before taxes by {gap:,.0f}",
        )
    )


def _check_period(
    fy: int,
    q: Optional[int],
    v: Mapping[str, float],
    out: list[Finding],
    non_operating: Sequence[str] = (),
) -> None:
    period = _label(fy, q)
    revenue, gross = _pick(v, _REVENUE), _pick(v, _GROSS)
    costs = [float(v[n]) for n in _COST if isinstance(v.get(n), (int, float))]
    if revenue is not None and gross is not None and costs:
        # a filer may carry more than one cost tag: any of them may be the one
        best = min(costs, key=lambda c: abs(revenue - c - gross))
        _identity(
            out,
            "gross_profit",
            period,
            "revenue - cost of revenue differs from gross profit",
            revenue - best,
            gross,
        )
    opex, op_income = _pick(v, _OPEX), _pick(v, _OPERATING_INCOME)
    if op_income is not None and opex is not None:
        # operating expenses are taken off gross profit, or, when the line is
        # total costs and expenses, off revenue
        bases = [b for b in (gross, revenue) if b is not None]
        if bases:
            best_base = min(bases, key=lambda b: abs(b - opex - op_income))
            _identity(
                out,
                "operating_income",
                period,
                "gross profit (or revenue) - operating expenses differs from operating income",
                best_base - opex,
                op_income,
            )
    pretax, tax = _pretax(v), _pick(v, _TAX)
    _check_non_operating(out, period, v, non_operating, op_income, pretax)
    profit, attributable, nci = (
        _pick(v, _PROFIT),
        _pick(v, _ATTRIBUTABLE),
        _pick(v, _NCI),
    )
    identity_holds = not any(
        part in name
        for name in v
        if not name.startswith(_PRETAX_PREFIX)  # that tag itself names "Extraordinary"
        for part in _BREAKS_NET_INCOME_IDENTITY
    )
    if identity_holds and pretax is not None and tax is not None:
        # a filing may show the tax line as a deduction in brackets, which is stored
        # as shown, so either sign of the line can be the one that reconciles
        reported = profit if profit is not None else attributable
        base = pretax - tax
        if reported is not None and abs(pretax + tax - reported) < abs(base - reported):
            base = pretax + tax
        if profit is not None:
            _identity(
                out,
                "net_income",
                period,
                "pretax - tax differs from net income (incl. non-controlling interest)",
                base,
                profit,
            )
        elif attributable is not None and nci is None:
            _identity(
                out,
                "net_income",
                period,
                "pretax - tax differs from net income",
                base,
                attributable,
            )
    if profit is not None and attributable is not None and nci is not None:
        _identity(
            out,
            "net_income_nci",
            period,
            "net income incl. non-controlling interest - non-controlling interest differs from net income attributable",
            profit - nci,
            attributable,
        )
    eps, shares, net = _pick(v, _EPS_BASIC), _pick(v, _SHARES_BASIC), _net_income(v)
    if eps is not None and shares and net is not None:
        expected = net / shares
        if abs(expected - eps) > max(0.0115, 0.02 * abs(eps)):
            out.append(
                Finding(
                    "eps",
                    WARNING,
                    period,
                    f"basic EPS {eps} does not match net income / shares ({expected:.3f})",
                )
            )
    if revenue is not None:
        if pretax is None:
            out.append(
                Finding(
                    "pretax_missing", WARNING, period, "income before taxes is missing"
                )
            )
        if _net_income(v) is None:
            out.append(
                Finding("net_income_missing", BLOCKING, period, "net income is missing")
            )
        if eps is None:
            out.append(Finding("eps_missing", WARNING, period, "basic EPS is missing"))


def _check_year(
    fy: int,
    annual: Optional[Mapping[str, float]],
    quarters: Mapping[int, Mapping[str, float]],
    out: list[Finding],
) -> None:
    period = _label(fy, None)
    if annual is None:
        return
    first_three = [quarters.get(n) for n in (1, 2, 3)]
    q4 = quarters.get(4)
    if all(first_three) and q4 is None and _pick(annual, _REVENUE) is not None:
        out.append(
            Finding(
                "q4_missing", BLOCKING, period, "annual figures exist but Q4 is missing"
            )
        )
    all_quarters = [first_three[0], first_three[1], first_three[2], q4]
    for name, a_val in annual.items():
        if not isinstance(a_val, (int, float)):
            continue
        kind = classify(name)
        parts = [qv.get(name) if qv else None for qv in all_quarters]
        if None in parts:
            present = [p for p in parts if p is not None]
            if len(present) >= 2 and name in _KEY_LINES:
                out.append(
                    Finding(
                        "annual_line_missing_quarters",
                        WARNING,
                        period,
                        f"{name} is annual and in {len(present)} quarters, not all four",
                    )
                )
            continue
        if kind is ConceptKind.FLOW:
            total = sum(parts)  # type: ignore[arg-type]
            gap = abs(total - a_val)
            if gap > _tolerance(total, a_val):
                severity = BLOCKING if gap > 0.02 * abs(a_val) else WARNING
                out.append(
                    Finding(
                        "quarters_sum",
                        severity,
                        period,
                        f"{name}: four quarters sum to {total:,.0f}, annual is {a_val:,.0f}",
                    )
                )
        elif kind is ConceptKind.WEIGHTED_SHARES:
            mean = sum(parts) / 4  # type: ignore[arg-type]
            if a_val and abs(mean - a_val) > 0.01 * abs(a_val):
                out.append(
                    Finding(
                        "shares_average",
                        WARNING,
                        period,
                        f"{name}: the quarters average {mean:,.0f}, annual is {a_val:,.0f}",
                    )
                )
    # a net income line in the quarters but not in the annual figures (or the reverse)
    for name in (*_ATTRIBUTABLE, *_PROFIT):
        in_quarters = sum(1 for qv in all_quarters if qv and name in qv)
        if in_quarters >= 2 and name not in annual:
            out.append(
                Finding(
                    "net_income_line_not_annual",
                    BLOCKING,
                    period,
                    f"{name} is in {in_quarters} quarters but missing from the annual figures",
                )
            )


_KEY_LINES = frozenset({*_ATTRIBUTABLE, *_PROFIT, *_EPS_BASIC})


def check_income_statement(
    annual: PeriodValues,
    quarterly: PeriodValues,
    *,
    non_operating: Sequence[str] = (),
) -> list[Finding]:
    """All findings for one company's income statement, oldest period first.

    *non_operating*: the tags of the lines the statement places between operating
    income and income before taxes (from the stored tree); without it that sum is
    not checked."""
    out: list[Finding] = []
    for (fy, q), values in sorted(
        annual.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)
    ):
        _check_period(fy, q, values, out, non_operating)
    for (fy, q), values in sorted(
        quarterly.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)
    ):
        _check_period(fy, q, values, out, non_operating)
    years = {fy for fy, _ in annual} | {fy for fy, _ in quarterly}
    for fy in sorted(years):
        by_q = {q: v for (y, q), v in quarterly.items() if y == fy and q}
        _check_year(fy, annual.get((fy, None)), by_q, out)
    return out


def summarize(findings: Iterable[Finding]) -> dict[str, int]:
    counts = {BLOCKING: 0, WARNING: 0}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    return counts
