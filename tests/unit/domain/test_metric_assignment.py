"""Which line of a company is which metric (D-244)."""

import pytest

from gotham.domain.metrics.assign import Figure, MetricLine, plan_metrics
from gotham.domain.metrics.catalog import METRICS, SUM, TOTAL

M = 1_000_000.0


def _line(line_id, concept, figures, *, label=None, path="001", metrics=None, **kw):
    """``figures`` is ``{year: value in millions}``."""
    return MetricLine(
        line_id,
        kw.get("statement", "income"),
        {"annual": (concept, label or concept.split(":")[-1], path)},
        {
            ("annual", year, 0): Figure(value * M, kw.get("calculated", False))
            for year, value in figures.items()
        },
        metrics or {},
        kw.get("not_metrics", {}),
    )


def _keys(plan, key):
    return {i: m[key] for i, m in plan.metrics.items() if key in m}


CONTRACTS = "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"


def _insurer(**over):
    """Files a part of its revenue under the tag most companies use for the total."""
    return [
        _line("part", CONTRACTS, over.get("part", {2023: 20, 2024: 24}), path="001"),
        _line("all", "us-gaap:Revenues", {2023: 170, 2024: 199}, path="002"),
        _line(
            "costs",
            "us-gaap:BenefitsLossesAndExpenses",
            {2023: 163, 2024: 192},
            path="003",
        ),
        _line(
            "pretax",
            "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
            "ExtraordinaryItemsNoncontrollingInterest",
            {2023: 7, 2024: 7},
            path="004",
        ),
    ]


def test_the_total_is_chosen_although_a_part_has_the_usual_tag():
    plan = plan_metrics(_insurer())

    assert _keys(plan, "revenue") == {
        "all": {"by": "rule", "status": "proven", "checked": 2}
    }
    assert "revenue" not in plan.review


def test_a_part_is_not_the_metric_where_the_total_is_missing():
    plan = plan_metrics(_insurer(part={2023: 20, 2024: 24, 2025: 25}))

    assert set(_keys(plan, "revenue")) == {"all"}
    assert plan.review["revenue"] == {"part": ["2025"]}


def test_a_tag_nobody_knows_gets_the_key_from_the_arithmetic():
    years = (2023, 2024)
    lines = [
        _line("sales", "custom:NetSales", dict.fromkeys(years, 100), label="Net sales"),
        _line("cost", "us-gaap:CostOfRevenue", dict.fromkeys(years, 60), path="002"),
        _line("gross", "us-gaap:GrossProfit", dict.fromkeys(years, 40), path="003"),
    ]

    plan = plan_metrics(lines)

    assert set(_keys(plan, "revenue")) == {"sales"}
    assert _keys(plan, "cost_of_revenue")["cost"]["status"] == "proven"


def test_an_unknown_tag_that_fits_in_one_year_only_is_left_to_a_person():
    lines = [
        _line("sales", "custom:NetSales", {2024: 100}, label="Net sales of goods"),
        _line("cost", "us-gaap:CostOfRevenue", {2024: 60}, path="002"),
        _line("gross", "us-gaap:GrossProfit", {2024: 40}, path="003"),
    ]

    plan = plan_metrics(lines)

    assert not _keys(plan, "revenue")
    assert plan.review["revenue"] == {"sales": ["2024"]}


def test_a_figure_we_computed_proves_nothing():
    lines = [
        _line("sales", CONTRACTS, {2024: 100}),
        _line("cost", "us-gaap:CostOfRevenue", {2024: 60}, path="002"),
        _line("gross", "us-gaap:GrossProfit", {2024: 40}, path="003", calculated=True),
    ]

    plan = plan_metrics(lines)

    assert _keys(plan, "revenue")["sales"]["status"] == "tag"


def test_a_new_line_takes_over_when_the_old_one_has_ended():
    lines = [
        _line("old", "us-gaap:SalesRevenueNet", {2016: 90, 2017: 95}),
        _line("new", CONTRACTS, {2017: 93, 2018: 99, 2019: 104}, path="002"),
        _line("cost", "us-gaap:CostOfRevenue", {2016: 50, 2017: 55}, path="003"),
        _line("gross", "us-gaap:GrossProfit", {2016: 40, 2017: 40}, path="004"),
    ]

    plan = plan_metrics(lines)

    revenue = _keys(plan, "revenue")
    assert "not_in" not in revenue["old"]
    assert revenue["new"]["not_in"] == {"annual": ["2017"]}
    assert "revenue" not in plan.review


def test_two_kinds_without_a_total_are_left_to_a_person():
    lines = [
        _line("goods", "us-gaap:CostOfGoodsSold", {2024: 5}),
        _line("services", "us-gaap:CostOfServices", {2024: 3}, path="002"),
    ]

    plan = plan_metrics(lines)

    assert not _keys(plan, "cost_of_revenue")
    assert set(plan.review["cost_of_revenue"]) == {"goods", "services"}


def test_net_income_is_the_parents_part():
    lines = [
        _line("whole", "us-gaap:ProfitLoss", {2024: 110}),
        _line("parent", "us-gaap:NetIncomeLoss", {2024: 100}, path="002"),
        _line(
            "common",
            "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
            {2024: 95},
            path="003",
        ),
    ]

    assert set(_keys(plan_metrics(lines), "net_income")) == {"parent"}


def test_revenue_is_never_smaller_than_a_part_of_it():
    lines = [
        _line("fees", CONTRACTS, {2024: 52}),
        _line("interest", "us-gaap:InterestIncomeExpenseNet", {2024: 500}, path="002"),
    ]

    assert not _keys(plan_metrics(lines), "revenue")


def test_total_costs_are_operating_expenses_only_without_a_cost_of_revenue():
    costs = _line("costs", "us-gaap:CostsAndExpenses", {2024: 80})
    cost_of_revenue = _line("cost", "us-gaap:CostOfRevenue", {2024: 60}, path="002")

    assert _keys(plan_metrics([costs]), "operating_expenses")
    assert not _keys(plan_metrics([costs, cost_of_revenue]), "operating_expenses")


def test_what_an_admin_set_stays():
    admin = {"revenue": {"by": "admin"}}
    lines = _insurer()
    lines[0] = lines[0]._replace(metrics=admin)

    plan = plan_metrics(lines)

    assert _keys(plan, "revenue") == {"part": {"by": "admin"}}


def test_a_second_run_changes_nothing():
    first = plan_metrics(_insurer())
    again = [
        ln._replace(metrics=first.metrics.get(ln.line_id, {})) for ln in _insurer()
    ]

    assert plan_metrics(again) == first


def test_the_catalog_names_each_metric_once_and_has_no_company_tags():
    keys = [m.key for m in METRICS]
    assert len(keys) == len(set(keys))
    for metric in METRICS:
        assert metric.meaning
        assert metric.tags
        for tag in metric.tags:
            assert tag.split(":")[0] in {"us-gaap", "ifrs-full", "custom"}, tag


@pytest.mark.parametrize("key", ["revenue", "cost_of_revenue", "operating_expenses"])
def test_metrics_with_parts_need_a_total(key):
    assert next(m for m in METRICS if m.key == key).choice == TOTAL


def _balance(line_id, tag, value, path):
    return _line(
        line_id, f"us-gaap:{tag}", {2024: value}, path=path, statement="balancesheet"
    )


def test_debt_filed_in_parts_is_the_sum_of_its_lines():
    lines = [
        _balance("due", "LongTermDebtCurrent", 586, "002.004"),
        _balance(
            "with_leases", "LongTermDebtAndCapitalLeaseObligationsCurrent", 600, "009"
        ),
        _balance("loans", "ShortTermBorrowings", 351, "002.007"),
    ]

    plan = plan_metrics(lines)

    debt = _keys(plan, "short_term_debt")
    assert set(debt) == {"due", "loans"}
    assert debt["due"]["status"] == "sum"
    assert "short_term_debt" not in plan.review


def test_a_total_of_the_debt_stands_alone_when_its_parts_add_up_to_it():
    lines = [
        _balance("all", "DebtCurrent", 937, "002.001"),
        _balance("due", "LongTermDebtCurrent", 586, "002.004"),
        _balance("loans", "ShortTermBorrowings", 351, "002.007"),
    ]

    assert set(_keys(plan_metrics(lines), "short_term_debt")) == {"all"}


def test_debt_that_may_be_counted_twice_is_left_to_a_person():
    lines = [
        _balance("all", "DebtCurrent", 48, "002.001"),
        _balance("loans", "ShortTermBorrowings", 47, "002.007"),
    ]

    plan = plan_metrics(lines)

    assert not _keys(plan, "short_term_debt")
    assert set(plan.review["short_term_debt"]) == {"all", "loans"}


def test_lease_payments_are_not_repaid_debt():
    lines = [
        _line("debt", "us-gaap:RepaymentsOfDebt", {2024: -298}, statement="cashflow"),
        _line(
            "lease",
            "us-gaap:FinanceLeasePrincipalPayments",
            {2024: -346},
            statement="cashflow",
        ),
    ]

    assert set(_keys(plan_metrics(lines), "debt_repayments")) == {"debt"}


def test_every_tag_of_a_part_is_a_tag_of_its_metric():
    for metric in METRICS:
        assert bool(metric.parts) == (metric.choice == SUM)
        for part in metric.parts:
            assert {*part.tags, *part.covers} <= set(metric.tags), metric.key


def test_one_debt_under_two_tags_is_not_added_twice():
    lines = [
        _balance("due", "LongTermDebtCurrent", 4000, "002.009"),
        _balance("notes", "ConvertibleDebtCurrent", 4000, "002.010"),
    ]

    plan = plan_metrics(lines)

    assert not _keys(plan, "short_term_debt")
    assert set(plan.review["short_term_debt"]) == {"due", "notes"}


def test_debt_with_leases_stands_in_when_the_line_without_them_ends():
    lines = [
        _line(
            "without",
            "us-gaap:LongTermDebtNoncurrent",
            {2022: 900, 2023: 800},
            path="002.001",
            statement="balancesheet",
        ),
        _line(
            "with",
            "us-gaap:LongTermDebtAndCapitalLeaseObligations",
            {2022: 950, 2023: 850, 2024: 700},
            path="002.002",
            statement="balancesheet",
        ),
    ]

    debt = _keys(plan_metrics(lines), "long_term_debt")

    assert debt["with"]["not_in"] == {"annual": ["2022", "2023"]}
    assert "without" in debt


def test_equity_with_a_minority_part_is_not_the_parents():
    whole = _balance(
        "whole",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        100_090_000_000,
        "002.003",
    )
    minority = _balance("minority", "MinorityInterest", 5_980_000_000, "002.003.009")

    assert set(_keys(plan_metrics([whole]), "stockholders_equity")) == {"whole"}
    assert not _keys(plan_metrics([whole, minority]), "stockholders_equity")


def test_profit_after_preferred_dividends_is_not_net_income():
    lines = [
        _line("parent", "x:ProfitOfTheCompany", {2024: 57_000_000}, path="011"),
        _line("preferred", "us-gaap:PreferredStockDividends", {2024: -116_000_000}),
        _line(
            "common",
            "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
            {2024: -59_000_000},
            path="013",
        ),
    ]

    assert not _keys(plan_metrics(lines), "net_income")
    assert set(_keys(plan_metrics(lines[1:]), "net_income")) == {"common"}


def test_our_total_wins_over_a_tag_that_is_a_part():
    lines = [
        _line("services", "us-gaap:CostOfGoodsAndServicesSold", {2024: 13_611}),
        _line("total", "system:CostOfRevenue", {2024: 18_700}, path="002"),
    ]

    cost = _keys(plan_metrics(lines), "cost_of_revenue")

    assert set(cost) == {"total"}
    assert cost["total"]["status"] == "ours"


def test_our_total_gives_way_to_a_proven_one_and_proves_nothing():
    filed = [
        _line("revenue", "us-gaap:Revenues", {2024: 100_000}, path="001"),
        _line("cost", "us-gaap:CostOfRevenue", {2024: 60_000}, path="002"),
        _line("gross", "us-gaap:GrossProfit", {2024: 40_000}, path="003"),
    ]
    ours = _line("ours", "system:CostOfRevenue", {2024: 55_000}, path="004")
    our_gross = _line("our_gross", "system:GrossProfit", {2024: 40_000}, path="005")

    cost = _keys(plan_metrics([*filed, ours]), "cost_of_revenue")
    assert set(cost) == {"cost"}

    revenue = _keys(plan_metrics([*filed[:2], our_gross]), "revenue")
    assert revenue["revenue"]["status"] == "tag"


def test_all_costs_are_not_the_operating_expenses_beside_our_cost_of_revenue():
    costs = _line("all", "us-gaap:CostsAndExpenses", {2024: 89_257})
    ours = _line("ours", "system:CostOfRevenue", {2024: 70_500}, path="002")

    assert set(_keys(plan_metrics([costs]), "operating_expenses")) == {"all"}
    assert not _keys(plan_metrics([costs, ours]), "operating_expenses")


def test_interest_earned_is_no_interest_expense():
    net = "us-gaap:InterestIncomeExpenseNonoperatingNet"

    def expense(*lines):
        return set(_keys(plan_metrics(lines), "interest_expense"))

    assert expense(_line("net", net, {2024: -5_000})) == {"net"}
    assert expense(_line("net", net, {2024: 5_000})) == set()
    own = _line("own", "us-gaap:InterestExpenseNonoperating", {2024: 900})
    assert expense(_line("net", net, {2024: -5_000}), own) == {"own"}


def test_no_tag_stands_for_two_metrics_that_exclude_each_other():
    """A tag in the list of another statement's metric is a slip of the pen."""
    paid = {t for m in METRICS if m.key == "interest_paid" for t in m.tags}
    cash = {t for m in METRICS if m.key == "operating_cash_flow" for t in m.tags}
    assert not paid & cash


def _two_totals(**said):
    """Two lines could be the revenue in 2024; the years before are clear."""
    return [
        _line("old", "us-gaap:Revenues", {2021: 10, 2022: 11, 2024: 90}),
        _line("new", CONTRACTS, {2024: 80}, path="002", **said),
    ]


def test_an_admins_answer_leaves_the_other_periods_to_the_rules():
    assert "revenue" in plan_metrics(_two_totals()).review

    said = {"revenue": {"by": "admin"}}
    plan = plan_metrics(_two_totals(metrics=said))

    keys = _keys(plan, "revenue")
    assert keys["new"] == {"by": "admin"}
    assert keys["old"]["not_in"] == {"annual": ["2024"]}
    assert "revenue" not in plan.review


def test_a_line_that_was_turned_down_is_not_asked_again():
    refused = {"revenue": ["2024"]}
    plan = plan_metrics(_two_totals(not_metrics=refused))
    assert set(_keys(plan, "revenue")) == {"old"}
    assert "revenue" not in plan.review

    later = [_line("only", CONTRACTS, {2023: 9, 2025: 10}, not_metrics=refused)]
    record = _keys(plan_metrics(later), "revenue")["only"]
    assert record["not_in"] == {"annual": ["2025"]}


def test_figures_that_prove_a_line_win_over_an_older_no():
    lines = _insurer()
    lines[1] = lines[1]._replace(not_metrics={"revenue": ["2022"]})
    assert set(_keys(plan_metrics(lines), "revenue")) == {"all"}


def test_a_line_under_the_total_is_a_part_even_when_its_figure_fits():
    lines = [
        _line("all", "us-gaap:Revenues", {2023: 45, 2024: 50}, path="001"),
        _line("goods", CONTRACTS, {2023: 12, 2024: 14}, path="001.001"),
        _line("cost", "us-gaap:CostOfRevenue", {2023: 8, 2024: 9}, path="002"),
        _line("gross", "us-gaap:GrossProfit", {2024: 5}, path="003"),
    ]
    assert set(_keys(plan_metrics(lines), "revenue")) == {"all"}


def test_an_insurers_cost_of_products_is_not_its_cost_of_revenue():
    products = _line("goods", "us-gaap:CostOfGoodsAndServicesSold", {2024: 21})
    claims = _line(
        "claims", "us-gaap:PolicyholderBenefitsAndClaimsIncurredNet", {2024: 140}
    )
    assert _keys(plan_metrics([products]), "cost_of_revenue")
    assert not _keys(plan_metrics([products, claims]), "cost_of_revenue")


def test_a_larger_line_under_a_smaller_one_is_no_part_of_it():
    lines = [
        _line("goods", "us-gaap:CostOfGoodsAndServicesSold", {2024: 499}, path="002"),
        _line("all", "us-gaap:CostOfRevenue", {2024: 619}, path="002.001"),
        _line("revenue", "us-gaap:Revenues", {2024: 1428}, path="001"),
        _line("gross", "us-gaap:GrossProfit", {2024: 809}, path="003"),
    ]
    assert set(_keys(plan_metrics(lines), "cost_of_revenue")) == {"all"}


def test_net_revenue_wins_over_gross():
    def revenue(*lines):
        return set(_keys(plan_metrics(lines), "revenue"))

    taxed = _line("taxed", CONTRACTS.replace("Excluding", "Including"), {2024: 25})
    sales = _line("sales", CONTRACTS, {2024: 23}, path="002")
    assert revenue(taxed) == {"taxed"}
    assert revenue(taxed, sales) == {"sales"}

    gross = _line("gross", "us-gaap:Revenues", {2024: 25})
    net = _line("net", "us-gaap:RevenuesNetOfInterestExpense", {2024: 23}, path="003")
    interest = _line("interest", "us-gaap:InterestExpense", {2024: 2}, path="002")
    assert revenue(gross, interest, net) == {"net"}
    provisions = interest._replace(figures={("annual", 2024, 0): Figure(1 * M)})
    assert "net" not in revenue(gross, provisions, net)


def test_of_two_unknown_lines_the_one_with_more_checks_is_the_metric():
    """Total revenue, and revenue after provisions: both fit some of the arithmetic."""

    def line(name, concept, value, path):
        label = f"Total revenues, {name}" if "Revenue" in concept else None
        figures = {2022: value, 2023: value}
        return _line(name, concept, figures, path=path, label=label)

    lines = [
        line("net", "x:RevenueAfterProvisions", 30, "007"),
        line("all", "x:TotalRevenue", 33, "005"),
        line("fees", "x:Fees", 20, "005.001"),
        line("cards", "x:Cards", 13, "005.002"),
        line("costs", "us-gaap:NoninterestExpense", 23, "008"),
        line("all_costs", "us-gaap:CostsAndExpenses", 26, "009"),
        line(
            "pretax",
            "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
            "ExtraordinaryItemsNoncontrollingInterest",
            7,
            "010",
        ),
    ]
    for order in (lines, lines[::-1]):
        assert set(_keys(plan_metrics(order), "revenue")) == {"all"}


def test_a_clear_name_is_enough_for_a_new_tag():
    lines = [
        _line("old", "ifrs-full:ProfitLossBeforeTax", {2023: 70, 2024: 80}, path="009"),
        _line(
            "new",
            "us-gaap:IncomeLossAttributableToParent",
            {2025: 90},
            label="Income before income taxes",
            path="010",
        ),
    ]
    pretax = _keys(plan_metrics(lines), "pretax_income")
    assert set(pretax) == {"old", "new"}
    assert pretax["new"] == {"by": "rule", "status": "name", "checked": 0}


@pytest.mark.parametrize(
    ("label", "path"),
    [
        ("Purchases of property and equipment not yet paid", "030"),
        ("Purchases of property and equipment", "404"),
    ],
)
def test_a_name_that_says_something_else_or_is_not_the_filings_gives_no_key(
    label, path
):
    line = _line(
        "x", "x:Purchases", {2024: 5}, label=label, path=path, statement="cashflow"
    )
    assert not _keys(plan_metrics([line]), "capex")


def test_two_lines_with_the_clear_name_and_other_figures_give_no_key():
    lines = [
        _line("a", "x:A", {2024: 5}, label="Income before income taxes", path="008"),
        _line("b", "x:B", {2024: 9}, label="Income before income taxes", path="009"),
    ]
    assert not _keys(plan_metrics(lines), "pretax_income")


def _products_and_services(**over):
    """Costs and expenses = cost of products + cost of services + research."""
    figures = {"all": 78, "products": 50, "services": 20, "research": 8, **over}
    lines = {
        "sales": ("us-gaap:Revenues", "Net sales", "001", 90),
        "all": ("us-gaap:CostsAndExpenses", "Costs and expenses", "002", None),
        "products": (
            "us-gaap:CostOfGoodsAndServicesSold",
            "Cost of sales - products",
            "002.001",
            None,
        ),
        "services": (
            "us-gaap:CostOfServices",
            "Cost of sales - services",
            "002.002",
            None,
        ),
        "research": (
            "us-gaap:ResearchAndDevelopmentExpense",
            over.pop("other", "Research and development"),
            "002.003",
            None,
        ),
    }
    return [
        _line(
            key,
            tag,
            dict.fromkeys((2023, 2024), value or figures[key]),
            label=label,
            path=path,
        )
        for key, (tag, label, path, value) in lines.items()
    ]


def test_products_and_services_are_the_cost_when_the_total_above_shows_both():
    plan = plan_metrics(_products_and_services())
    cost = _keys(plan, "cost_of_revenue")
    assert {i: m["status"] for i, m in cost.items()} == {
        "products": "sum",
        "services": "sum",
    }
    assert "cost_of_revenue" not in plan.review


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"all": 58}, id="products already include services"),
        pytest.param({"other": "Financing cost"}, id="a third cost beside them"),
        pytest.param({"products": 80, "all": 108}, id="more than the revenue"),
    ],
)
def test_products_and_services_stay_open_when_that_is_not_shown(over):
    plan = plan_metrics(_products_and_services(**over))
    assert not _keys(plan, "cost_of_revenue")
    assert set(plan.review["cost_of_revenue"]) == {"products", "services"}


def test_a_figure_counts_by_the_tag_it_was_filed_under():
    """D-261: a row carries only its latest tag; the earlier years used another."""
    payable, trade = "us-gaap:AccountsPayableCurrent", "us-gaap:AccountsPayableTrade"
    line = _line("payable", trade, {}, statement="balancesheet")
    line = line._replace(
        figures={
            ("annual", 2019, 0): Figure(5 * M, tag=payable),
            ("annual", 2020, 0): Figure(6 * M, tag=trade),
        }
    )

    record = _keys(plan_metrics([line]), "accounts_payable")["payable"]

    assert "not_in" not in record
