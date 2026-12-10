"""decide_mapping refuses to merge differently named breakdown members (D-198)."""

from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

_STORED = [
    {"concept": "us-gaap:Revenues", "path": "001", "dimension_concept": False},
    {
        "concept": "x:CommercialMember",
        "path": "001.001",
        "parent_concept": "us-gaap:Revenues",
        "dimension_concept": True,
    },
    {
        "concept": "x:InvestmentAgreementMember",
        "path": "001.002",
        "parent_concept": "us-gaap:Revenues",
        "dimension_concept": True,
    },
]
_FILING = [
    {"concept": "us-gaap:Revenues", "dimension_concept": False},
    {"concept": "x:CommercialSegmentMember", "dimension_concept": True},
    {"concept": "x:InvestmentAgreementMember", "dimension_concept": True},
]


def _decide(concept, same_as):
    tools = {t.name: t for t in build_unified_hierarchy_tools(_STORED, _FILING, {})}
    return tools["decide_mapping"].invoke(
        {"concept_json": {"concept": concept, "same_as": same_as}}
    )


def test_a_member_cannot_merge_into_a_differently_named_member():
    out = _decide("x:InvestmentAgreementMember", "x:CommercialMember")
    assert out.startswith("Error") and "different breakdown members" in out


def test_a_renamed_member_with_the_same_meaning_still_merges():
    assert _decide("x:CommercialSegmentMember", "x:CommercialMember").startswith("OK")
