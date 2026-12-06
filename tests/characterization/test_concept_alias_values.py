"""Characterization: the concept alias groups that were exact copies (C11e,
DUP-17). Values (and order, for the tuples: earlier entries win) as each
module had them before ``domain/concepts/aliases.py`` (D-66)."""

from __future__ import annotations

REVENUE = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "SalesRevenueServicesNet",
    "RevenueFromSaleOfGoods",
    "Revenue",
)
COST = (
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "CostOfGoodsSold",
    "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
    "CostOfSales",
)
MARKERS = {
    "Revenues",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "RevenueFromContractWithCustomer",
    "GrossProfit",
    "OperatingIncomeLoss",
    "CostOfRevenue",
    "CostOfGoodsAndServicesSold",
}


def test_alias_groups_keep_their_values():
    from gotham.application.filings.tools import xbrl
    from gotham.domain.concepts import derived
    from gotham.infrastructure.verification import sec_html_gate as gate

    assert derived._REVENUE_LOCALS == REVENUE
    assert derived._COST_OF_REVENUE_LOCALS == COST
    assert gate._DERIVED_IDENTITY_OPERANDS["GrossProfit"] == (
        REVENUE,
        COST,
        "sub_abs_rhs",
    )
    assert set(xbrl.REVENUE_MARKERS) == MARKERS


def test_the_shared_groups_hold_the_same_values():
    from gotham.domain.concepts import aliases

    assert aliases.GROSS_PROFIT_REVENUE_LOCALS == REVENUE
    assert aliases.GROSS_PROFIT_COST_LOCALS == COST
    assert aliases.INCOME_STATEMENT_MARKERS == MARKERS
