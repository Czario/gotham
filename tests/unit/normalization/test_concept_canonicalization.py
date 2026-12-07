"""Unit tests for cross-era concept canonicalization."""

import pytest

from gotham.domain.concepts.canonical import (
    canonical_concept,
)


class TestCanonicalConcept:
    def test_identity_for_unknown_concept(self):
        assert (
            canonical_concept("us-gaap:SomeRandomConcept")
            == "us-gaap:SomeRandomConcept"
        )

    def test_empty_and_none_safe(self):
        assert canonical_concept("") == ""
        assert canonical_concept(None) is None

    @pytest.mark.parametrize(
        "variant,canonical",
        [
            (
                "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
                "us-gaap:NetCashProvidedByUsedInOperatingActivities",
            ),
            (
                "us-gaap:NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
                "us-gaap:NetCashProvidedByUsedInInvestingActivities",
            ),
            (
                "us-gaap:NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
                "us-gaap:NetCashProvidedByUsedInFinancingActivities",
            ),
            (
                "us-gaap:Revenues",
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            ),
            (
                "us-gaap:SalesRevenueNet",
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            ),
            (
                "us-gaap:CashAndCashEquivalentsPeriodIncreaseDecrease",
                "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
            ),
            (
                "us-gaap:CashAndCashEquivalentsAtCarryingValue",
                "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            ),
            ("us-gaap:IncomeTaxesPaid", "us-gaap:IncomeTaxesPaidNet"),
            ("us-gaap:InterestPaid", "us-gaap:InterestPaidNet"),
            ("us-gaap:PaymentsOfDividends", "us-gaap:PaymentsOfDividendsCommonStock"),
        ],
    )
    def test_known_equivalences(self, variant, canonical):
        assert canonical_concept(variant) == canonical

    def test_canonical_maps_to_itself(self):
        # The canonical member of a class is stable under canonicalization.
        canon = "us-gaap:NetCashProvidedByUsedInOperatingActivities"
        assert canonical_concept(canon) == canon

    def test_idempotent(self):
        once = canonical_concept("us-gaap:Revenues")
        assert canonical_concept(once) == once
