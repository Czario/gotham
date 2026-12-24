"""How a concept's Q4 is found depends on what kind of number it is (D-184)."""

from __future__ import annotations

import pytest

from gotham.domain.statements.concept_kind import (
    ConceptKind,
    classify,
    eps_inputs,
    q4_eps,
    q4_weighted_shares,
)


@pytest.mark.parametrize(
    ("concept", "kind"),
    [
        ("us-gaap:Revenues", ConceptKind.FLOW),
        ("us-gaap:NetIncomeLoss", ConceptKind.FLOW),
        ("us-gaap:CommonStockDividendsPerShareDeclared", ConceptKind.FLOW),
        ("us-gaap:IncomeLossFromContinuingOperationsPerBasicShare", ConceptKind.FLOW),
        ("us-gaap:EarningsPerShareBasic", ConceptKind.EPS),
        ("us-gaap:EarningsPerShareDiluted", ConceptKind.EPS),
        ("EarningsPerShareBasicAndDiluted", ConceptKind.EPS),
        (
            "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
            ConceptKind.WEIGHTED_SHARES,
        ),
        (
            "us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding",
            ConceptKind.WEIGHTED_SHARES,
        ),
        ("us-gaap:CommonStockSharesOutstanding", ConceptKind.SHARES_ON_DATE),
        ("system:OperatingMargin", ConceptKind.RATE),
        ("us-gaap:EffectiveIncomeTaxRateContinuingOperations", ConceptKind.RATE),
    ],
)
def test_classify(concept, kind):
    assert classify(concept) is kind


def test_weighted_shares_q4_uses_the_annual_as_the_average_of_four_quarters():
    # a real-shaped year: the annual average was 1,923,617,000, the quarters 1.821B / 1.895B / 1.964B
    q4 = q4_weighted_shares(1_923_617_000, 1_821_158_000, 1_894_606_000, 1_964_395_000)
    assert q4 == 2_014_309_000  # not the annual figure


def test_weighted_shares_q4_is_withheld_when_it_is_not_positive():
    # 2.5 times the year is no stock split (D-323)
    assert q4_weighted_shares(100.0, 250.0, 250.0, 250.0) is None


def test_q4_eps_is_net_income_over_shares_to_a_cent():
    # Q4: 76.9M over 2.25B shares is 0.034, not annual-minus-quarters 0.04
    assert q4_eps(76_936_000, 2_250_163_000) == 0.03
    assert q4_eps(1.0, 0) is None


def test_eps_inputs_pick_basic_or_diluted_lines():
    nets, shares = eps_inputs("us-gaap:EarningsPerShareBasic") or ((), ())
    assert nets[0] == "NetIncomeLossAvailableToCommonStockholdersBasic"
    assert shares[0] == "WeightedAverageNumberOfSharesOutstandingBasic"
    _, diluted = eps_inputs("us-gaap:EarningsPerShareDiluted") or ((), ())
    assert diluted[0] == "WeightedAverageNumberOfDilutedSharesOutstanding"
    assert eps_inputs("us-gaap:Revenues") is None
