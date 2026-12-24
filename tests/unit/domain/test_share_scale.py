"""Share counts tagged a thousand times too small (D-314)."""

from gotham.domain.statements.share_scale import share_factors
from gotham.infrastructure.xbrl.statement_processor import (
    EnhancedFinancialStatementProcessor,
)

BASIC = "WeightedAverageNumberOfSharesOutstandingBasic"
DILUTED = "WeightedAverageNumberOfDilutedSharesOutstanding"


def _quarter(basic, diluted, eps=0.23):
    return {
        "NetIncomeLoss": 135_219_000,
        "EarningsPerShareBasic": eps,
        "EarningsPerShareDiluted": 0.22,
        BASIC: basic,
        DILUTED: diluted,
    }


def test_the_earnings_per_share_prove_the_thousands():
    assert share_factors(_quarter(594_802, 613_474)) == {BASIC: 1000, DILUTED: 1000}


def test_a_right_count_or_no_proof_changes_nothing():
    assert share_factors(_quarter(594_802_000, 613_474_000)) == {}
    assert share_factors(_quarter(594_802, 613_474_000, eps=0.01)) == {}
    assert share_factors({BASIC: 594_802, "EarningsPerShareBasic": 0.23}) == {}


def test_the_tags_can_be_of_any_taxonomy_or_the_companys_own():
    foreign = {
        "ProfitLossAttributableToOwnersOfParent": 135_219_000,
        "BasicEarningsLossPerShare": 0.23,
        "DilutedEarningsLossPerShare": 0.22,
        "WeightedAverageShares": 594_802,
        "AdjustedWeightedAverageShares": 613_474,
    }
    assert share_factors(foreign) == {
        "WeightedAverageShares": 1000,
        "AdjustedWeightedAverageShares": 1000,
    }


def test_one_count_can_be_right_and_the_other_a_thousand_times_too_small():
    found = share_factors(_quarter(594_802, 613_474_000))
    assert list(found.values()) == [1000]


def test_a_profit_tagged_in_thousands_too_does_not_hide_the_fault():
    figures = {**_quarter(594_802, 613_474), "NetIncomeLossOther": 135_219}
    assert set(share_factors(figures).values()) == {1000}


def test_counts_that_would_not_be_of_one_size_stay():
    assert share_factors(_quarter(594_802, 9_000)) == {}


def test_a_count_without_a_usable_rate_goes_with_the_other_one():
    figures = {**_quarter(594_802, 613_474), "EarningsPerShareDiluted": 220_000}
    assert set(share_factors(figures).values()) == {1000}
    assert len(share_factors(figures)) == 2


def test_the_shares_added_by_dilution_go_with_the_counts():
    extra = "WeightedAverageNumberDilutedSharesOutstandingAdjustment"
    found = share_factors({**_quarter(594_802, 613_474), extra: 18_672})
    assert found[extra] == 1000 and len(found) == 3


def test_the_earlier_columns_of_a_filing_are_corrected_too():
    """The filing of a year later repeats 594,802 for the same quarter."""
    earlier = _quarter(594_802, 613_474)
    items = [
        {
            "concept": f"us-gaap:{tag}",
            "value": str(value * (1000 if "Weighted" in tag else 1)),
            "comparative_facts": [{"period": "2011-05-01", "value": float(value)}],
        }
        for tag, value in earlier.items()
    ]
    EnhancedFinancialStatementProcessor._correct_share_counts(items)
    counts = [i for i in items if "Weighted" in i["concept"]]
    assert [i["comparative_facts"][0]["value"] for i in counts] == [
        594_802_000,
        613_474_000,
    ]
    assert [float(i["value"]) for i in counts] == [594_802_000, 613_474_000]
