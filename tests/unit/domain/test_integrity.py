"""Income statement checks across periods (D-185), on made-up numbers."""

from __future__ import annotations

from gotham.domain.statements.integrity import (
    BLOCKING,
    check_income_statement,
    summarize,
)

REV = "RevenueFromContractWithCustomerExcludingAssessedTax"
PRETAX = "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"


def _q(rev, cost, opex, other, tax, nci=None, shares=1_000_000_000, eps=None):
    gross = rev - cost
    oi = gross - opex
    pretax = oi + other
    profit = pretax - tax
    attributable = profit - (nci or 0)
    out = {
        REV: rev,
        "CostOfRevenue": cost,
        "GrossProfit": gross,
        "OperatingExpenses": opex,
        "OperatingIncomeLoss": oi,
        "OtherNonoperatingIncomeExpense": other,
        PRETAX: pretax,
        "IncomeTaxExpenseBenefit": tax,
        "ProfitLoss": profit,
        "NetIncomeLoss": attributable,
        "WeightedAverageNumberOfSharesOutstandingBasic": shares,
        "EarningsPerShareBasic": eps
        if eps is not None
        else round(attributable / shares, 2),
    }
    if nci is not None:
        out["NetIncomeLossAttributableToNoncontrollingInterest"] = nci
    return out


def _year(fy=2024):
    qs = {
        n: _q(1000e6 * n, 300e6 * n, 400e6, 20e6, 10e6, nci=1e6) for n in (1, 2, 3, 4)
    }
    annual = {
        k: sum(qs[n][k] for n in qs)
        for k in qs[1]
        if "Shares" not in k and "PerShare" not in k
    }
    annual["WeightedAverageNumberOfSharesOutstandingBasic"] = 1_000_000_000
    annual["EarningsPerShareBasic"] = round(annual["NetIncomeLoss"] / 1e9, 2)
    return {(fy, None): annual}, {(fy, n): qs[n] for n in qs}


def codes(findings):
    return sorted({f.code for f in findings})


def test_a_consistent_year_has_no_findings():
    annual, quarterly = _year()
    assert check_income_statement(annual, quarterly) == []


def test_net_income_identity_and_nci_are_checked():
    annual, quarterly = _year()
    quarterly[(2024, 4)]["ProfitLoss"] -= (
        9.6e6  # net income including non-controlling interest
    )
    found = check_income_statement(annual, quarterly)
    assert "net_income" in codes(found) and all(
        f.severity == BLOCKING for f in found if f.code == "net_income"
    )


def test_quarters_that_do_not_sum_to_the_year_are_blocking_when_far_off():
    annual, quarterly = _year()
    quarterly[(2024, 4)][REV] += 500e6
    found = [
        f for f in check_income_statement(annual, quarterly) if f.code == "quarters_sum"
    ]
    assert found and found[0].severity == BLOCKING


def test_a_missing_q4_and_a_missing_annual_net_income_line_are_found():
    annual, quarterly = _year()
    del quarterly[(2024, 4)]
    assert "q4_missing" in codes(check_income_statement(annual, quarterly))
    annual, quarterly = _year()
    del annual[(2024, None)]["NetIncomeLoss"]
    assert "net_income_line_not_annual" in codes(
        check_income_statement(annual, quarterly)
    )


def test_missing_pretax_and_eps_are_reported_per_period():
    annual, quarterly = _year()
    del quarterly[(2024, 2)][PRETAX]
    del quarterly[(2024, 3)]["EarningsPerShareBasic"]
    found = check_income_statement(annual, quarterly)
    assert {(f.code, f.period) for f in found} >= {
        ("pretax_missing", "FY2024 Q2"),
        ("eps_missing", "FY2024 Q3"),
    }


def test_eps_that_does_not_match_net_income_over_shares_is_a_warning():
    annual, quarterly = _year()
    quarterly[(2024, 1)]["EarningsPerShareBasic"] = 5.0
    eps = [f for f in check_income_statement(annual, quarterly) if f.code == "eps"]
    assert eps and eps[0].severity == "warning"


def test_weighted_shares_of_a_year_should_average_the_quarters():
    annual, quarterly = _year()
    quarterly[(2024, 4)]["WeightedAverageNumberOfSharesOutstandingBasic"] = (
        1_200_000_000
    )
    assert "shares_average" in codes(check_income_statement(annual, quarterly))


def test_pretax_components_allow_a_nested_line_but_not_a_wrong_sign():
    annual, quarterly = _year()
    lines = ["InterestExpense", "OtherNonoperatingIncomeExpense"]
    # interest expense already inside "other": gap is exactly minus that line
    quarterly[(2024, 1)]["InterestExpense"] = -2e6
    assert "pretax_components" not in codes(
        check_income_statement(annual, quarterly, non_operating=lines)
    )
    quarterly[(2024, 1)]["InterestExpense"] = -2e6
    quarterly[(2024, 1)]["OtherNonoperatingIncomeExpense"] += (
        7e6  # not explained by a nested line
    )
    assert "pretax_components" in codes(
        check_income_statement(annual, quarterly, non_operating=lines)
    )


def test_discontinued_operations_skip_the_net_income_identity():
    annual, quarterly = _year()
    quarterly[(2024, 1)]["IncomeLossFromDiscontinuedOperationsNetOfTax"] = 50e6
    quarterly[(2024, 1)]["ProfitLoss"] += 50e6
    assert "net_income" not in codes(check_income_statement(annual, quarterly))


def test_summarize_counts_by_severity():
    annual, quarterly = _year()
    del quarterly[(2024, 4)]
    counts = summarize(check_income_statement(annual, quarterly))
    assert counts[BLOCKING] >= 1


def test_tax_shown_as_a_bracketed_deduction_still_reconciles():
    """A filing may print the provision as (4); it is stored negative (D-202)."""
    annual, quarterly = _year()
    for row in [*annual.values(), *quarterly.values()]:
        row["IncomeTaxExpenseBenefit"] = -row["IncomeTaxExpenseBenefit"]
    assert check_income_statement(annual, quarterly) == []
