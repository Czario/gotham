"""Concept alias groups shared by more than one module (C11e, DUP-17).

Only groups that were exact copies live here (D-66). The other revenue and
total lists in the code base differ in members because they do different
jobs (validation, hierarchy roots, plausibility, sibling detection), so they
stay with their users.
"""

from __future__ import annotations

#: Revenue concepts (local names) used as the gross-profit minuend, in
#: priority order: the first one present wins.
GROSS_PROFIT_REVENUE_LOCALS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "SalesRevenueServicesNet",
    "RevenueFromSaleOfGoods",
    "Revenue",
)

#: Cost-of-revenue concepts (local names) used as the gross-profit
#: subtrahend, in priority order.
GROSS_PROFIT_COST_LOCALS = (
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "CostOfGoodsSold",
    "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
    "CostOfSales",
)

#: Concepts whose presence shows a statement really is an income statement
#: (matched as substrings of concept names by the filings tools).
INCOME_STATEMENT_MARKERS = frozenset(
    {
        "Revenues",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "RevenueFromContractWithCustomer",
        "GrossProfit",
        "OperatingIncomeLoss",
        "CostOfRevenue",
        "CostOfGoodsAndServicesSold",
    }
)

__all__ = [
    "GROSS_PROFIT_COST_LOCALS",
    "GROSS_PROFIT_REVENUE_LOCALS",
    "INCOME_STATEMENT_MARKERS",
]
