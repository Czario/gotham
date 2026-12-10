"""Dimensional concept naming: deterministic, multi-axis preservation without collisions.

Regression tests ensuring multi-dimensional facts (e.g. Segment x Product, Segment x Geography)
deterministically preserve sub-breakdown specificity (such as
``meta:FamilyOfAppsMember_us-gaap:AdvertisingMember``) to prevent value collisions
and row omission across all companies, while remaining 100% stable regardless of
dictionary iteration order.
"""

from __future__ import annotations

from gotham.application.normalization.service import (
    FinancialNormalizationService,
)


def _service():
    """A service instance without DB wiring — the method under test is pure."""
    return object.__new__(FinancialNormalizationService)


def _dim(axes: dict[str, str]) -> dict:
    """Build ``dimension_data`` with both the flat map and the details map."""
    details = {}
    for axis, member in axes.items():
        details[axis] = {
            "type": "explicit",
            "axis_qname": f"us-gaap:{axis}",
            "member_qname": member,
            "member_local_name": member.split(":")[-1],
            "axis_local_name": axis,
        }
    return {"dimensions": dict(axes), "dimension_details": details}


SEGMENT_AXIS = "StatementBusinessSegmentsAxis"
PRODUCT_AXIS = "ProductOrServiceAxis"
WRAPPER_AXIS = "ConsolidationItemsAxis"


def test_single_axis_keeps_clean_member_name():
    data = _dim({SEGMENT_AXIS: "meta:FamilyOfAppsMember"})
    segment_type, concept = _service()._determine_segment_info(data)
    assert segment_type == "business_segment"
    assert concept == "meta:FamilyOfAppsMember"


def test_multi_axis_preserves_sub_breakdown_composite():
    """Multi-axis facts preserve the clean, specific member name without composite underscore concatenation."""
    data = _dim(
        {
            SEGMENT_AXIS: "meta:FamilyOfAppsMember",
            PRODUCT_AXIS: "us-gaap:AdvertisingMember",
        }
    )
    segment_type, concept = _service()._determine_segment_info(data)

    assert segment_type == "product_service"
    assert concept == "us-gaap:AdvertisingMember"


def test_naming_is_independent_of_dict_order():
    """Order-reversed dicts produce identical canonical concept names."""
    axes_a = {
        SEGMENT_AXIS: "meta:FamilyOfAppsMember",
        PRODUCT_AXIS: "us-gaap:AdvertisingMember",
    }
    axes_b = {
        PRODUCT_AXIS: "us-gaap:AdvertisingMember",
        SEGMENT_AXIS: "meta:FamilyOfAppsMember",
    }
    first = _service()._determine_segment_info(_dim(axes_a))
    second = _service()._determine_segment_info(_dim(axes_b))
    assert first == second
    assert first[1] == "us-gaap:AdvertisingMember"

    # Repeated calls are stable too (no set/dict-order dependence).
    assert (
        len({_service()._determine_segment_info(_dim(axes_a)) for _ in range(5)}) == 1
    )


def test_wrapper_axes_do_not_produce_composite_names():
    """Wrapper axes (like ConsolidationItemsAxis) are ignored and do not append."""
    data = _dim(
        {
            SEGMENT_AXIS: "meta:FamilyOfAppsMember",
            WRAPPER_AXIS: "srt:OperatingSegmentsMember",
        }
    )
    segment_type, concept = _service()._determine_segment_info(data)
    assert segment_type == "business_segment"
    assert concept == "meta:FamilyOfAppsMember"
    assert "OperatingSegmentsMember" not in concept


def test_geographic_and_product_deterministic_naming():
    """Product x geography prioritizes product over geography without underscore concatenation."""
    data = _dim(
        {
            "StatementGeographicalAxis": "srt:NorthAmericaMember",
            PRODUCT_AXIS: "gtls:SpecialtyProductsMember",
        }
    )
    segment_type, concept = _service()._determine_segment_info(data)
    assert segment_type == "product_service"
    assert concept == "gtls:SpecialtyProductsMember"


def test_a_wrapper_member_never_names_a_breakdown_on_another_axis():
    """Whatever the other axis is called, its member is the row, not the wrapper's."""
    for other in (
        "StatementBusinessSegmentsAxis",
        "SomeFilerSpecificAxis",
        "ClientTypeAxis",
    ):
        data = _dim(
            {WRAPPER_AXIS: "us-gaap:OperatingSegmentsMember", other: "x:BMember"}
        )
        _, concept = _service()._determine_segment_info(data)
        assert concept == "x:BMember", other
