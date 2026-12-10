"""Breakdown coverage: what the filing reports against what was stored (D-189)."""

from gotham.domain.statements.coverage import (
    Stored,
    expected_breakdowns,
    missing_breakdowns,
)

REV = "us-gaap:Revenues"


def _item(*facts):
    return {"concept": REV, "dimensional_facts": list(facts)}


def _fact(
    dims, value=1.0, name=REV, period="2024-01-01 00:00:00 to 2025-01-01 00:00:00"
):
    return {"dimensions": dims, "value": value, "concept_name": name, "period": period}


SEG = "StatementBusinessSegmentsAxis"


def test_a_stored_member_covers_the_fact_even_under_another_name():
    exp = expected_breakdowns(
        [("income", [_item(_fact({SEG: "acme:CommercialMember"}))])]
    )
    assert not missing_breakdowns(
        exp,
        [
            Stored(
                "income",
                "Revenues",
                ("acme:CommercialOperatingSegmentMember",),
                (("2024-12-31", 1.0),),
            )
        ],
    )
    assert not missing_breakdowns(
        exp,
        [
            Stored(
                "income",
                "Revenues",
                ("x:Other", "acme:CommercialMember"),
                (("2024-12-31", 1.0),),
            )
        ],
    )


def test_a_member_nobody_stored_is_missing():
    exp = expected_breakdowns(
        [("income", [_item(_fact({SEG: "acme:GovernmentMember"}))])]
    )
    miss = missing_breakdowns(
        exp, [Stored("income", "Revenues", ("acme:CommercialMember",))]
    )
    assert [g.expected.members for g in miss] == [("acme:GovernmentMember",)]


def test_same_member_under_another_line_or_statement_does_not_count():
    exp = expected_breakdowns(
        [("income", [_item(_fact({SEG: "acme:GovernmentMember"}))])]
    )
    assert missing_breakdowns(
        exp, [Stored("income", "CostOfRevenue", ("acme:GovernmentMember",))]
    )
    assert missing_breakdowns(
        exp, [Stored("balance", "Revenues", ("acme:GovernmentMember",))]
    )


def test_disclosure_only_aggregate_valueless_and_dimensionless_facts_are_not_expected():
    facts = [
        _fact(
            {"ConcentrationRiskByTypeAxis": "us-gaap:GeographicConcentrationRiskMember"}
        ),
        _fact({"ConsolidationItemsAxis": "us-gaap:OperatingSegmentsMember"}),
        _fact({SEG: "acme:GovernmentMember"}, value=None),
        _fact({}),
    ]
    assert expected_breakdowns([("income", [_item(*facts)])]) == set()


def test_a_geography_fact_with_a_concentration_companion_is_expected():
    f = _fact(
        {
            "StatementGeographicalAxis": "country:US",
            "ConcentrationRiskByTypeAxis": "us-gaap:GeographicConcentrationRiskMember",
        }
    )
    exp = expected_breakdowns([("income", [_item(f)])])
    assert missing_breakdowns(exp, [])  # nothing stored: reported as missing


def test_a_row_stored_for_another_period_is_a_period_gap():
    exp = expected_breakdowns(
        [("income", [_item(_fact({SEG: "acme:GovernmentMember"}, 50.0))])]
    )
    other_year = Stored(
        "income", "Revenues", ("acme:GovernmentMember",), (("2023-12-31", 50.0),)
    )
    [gap] = missing_breakdowns(exp, [other_year])
    assert gap.kind == "period"


def test_the_extractors_next_day_end_matches_and_a_different_value_is_a_value_gap():
    exp = expected_breakdowns(
        [("income", [_item(_fact({SEG: "acme:GovernmentMember"}, 50.0))])]
    )
    ok = Stored(
        "income", "Revenues", ("acme:GovernmentMember",), (("2024-12-31", 50.0),)
    )
    assert missing_breakdowns(exp, [ok]) == []
    bad = Stored(
        "income", "Revenues", ("acme:GovernmentMember",), (("2024-12-31", 60.0),)
    )
    [gap] = missing_breakdowns(exp, [bad])
    assert gap.kind == "value" and gap.stored_value == 60.0
    # a sign difference is not a value difference (statements show expenses positive)
    neg = Stored(
        "income", "Revenues", ("acme:GovernmentMember",), (("2024-12-31", -50.0),)
    )
    assert missing_breakdowns(exp, [neg]) == []


def test_year_to_date_durations_are_not_expected():
    ytd = _fact(
        {SEG: "acme:GovernmentMember"},
        period="2024-01-01 00:00:00 to 2024-07-01 00:00:00",
    )
    assert expected_breakdowns([("income", [_item(ytd)])]) == set()
