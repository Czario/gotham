"""Which axes break a statement line down, and which members mean the same (D-186)."""

from gotham.domain.concepts.dimension_axes import (
    is_disclosure_axis,
    member_stem,
    same_member,
)
from gotham.infrastructure.xbrl.dimensional_context_filters import (
    DimensionalContextFilter,
)


def test_disclosure_axes_are_recognised_with_or_without_prefix():
    assert is_disclosure_axis("us-gaap:ConcentrationRiskByTypeAxis")
    assert is_disclosure_axis("RelatedPartyTransactionsByRelatedPartyAxis")
    assert not is_disclosure_axis("us-gaap:StatementBusinessSegmentsAxis")
    assert not is_disclosure_axis("srt:ProductOrServiceAxis")
    assert not is_disclosure_axis("AwardTypeAxis")


def test_same_segment_named_two_ways_is_one_member():
    assert member_stem("acme:CommercialOperatingSegmentMember") == "commercial"
    assert same_member("acme:CommercialMember", "acme:CommercialOperatingSegmentMember")
    assert not same_member("acme:CommercialMember", "acme:GovernmentMember")
    assert not same_member("us-gaap:GovernmentMember", "acme:GovernmentMember")


def test_a_member_that_is_only_noise_keeps_its_name():
    assert member_stem("us-gaap:OperatingSegmentsMember") == "operatingsegments"


def test_the_filter_drops_disclosure_axis_facts_only():
    drop = {
        "dimensions": {
            "ConcentrationRiskByTypeAxis": "GeographicConcentrationRiskMember"
        }
    }
    keep = {"dimensions": {"StatementBusinessSegmentsAxis": "acme:GovernmentMember"}}
    assert DimensionalContextFilter.should_exclude_dimensional_fact(drop)
    assert not DimensionalContextFilter.should_exclude_dimensional_fact(keep)


def test_wrapper_axes_are_not_part_of_the_breakdown():
    from gotham.domain.concepts.dimension_axes import real_axes

    dims = {
        "ConsolidationItemsAxis": "OperatingSegmentsMember",
        "AnyOtherAxis": "x:BMember",
    }
    assert real_axes(dims) == {"AnyOtherAxis": "x:BMember"}
    assert real_axes({"ConsolidationItemsAxis": "OperatingSegmentsMember"}) == {}
    assert real_axes(None) == {}


def test_a_disclosure_axis_next_to_a_real_breakdown_is_only_a_companion():
    from gotham.domain.concepts.dimension_axes import only_disclosure_axes

    assert only_disclosure_axes(["ConcentrationRiskByTypeAxis"])
    assert only_disclosure_axes(
        ["ConsolidationItemsAxis", "ConcentrationRiskByTypeAxis"]
    )
    assert not only_disclosure_axes(
        ["StatementGeographicalAxis", "ConcentrationRiskByTypeAxis"]
    )
    assert not only_disclosure_axes([])
    geo = {
        "dimensions": {
            "StatementGeographicalAxis": "US",
            "ConcentrationRiskByTypeAxis": "GeographicConcentrationRiskMember",
        }
    }
    assert not DimensionalContextFilter.should_exclude_dimensional_fact(geo)
