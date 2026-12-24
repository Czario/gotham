"""The amount of a line a statement prints only by member (D-289)."""

from gotham.domain.statements.printed_members import (
    MemberFact,
    sums_of_printed_members,
)

PLACE = "us-gaap:BalanceSheetLocationAxis"
PRINTED = {PLACE: {"x:Prepaid": None, "x:OtherAssets": None}}


def _fact(member, value, period="Q1", axis=PLACE):
    return MemberFact(period, {axis: member}, value)


def _values(facts, printed=PRINTED):
    return {p: s.value for p, s in sums_of_printed_members(facts, printed).items()}


def test_a_line_printed_in_two_places_is_their_sum():
    facts = [
        _fact("x:Prepaid", 224.0),
        _fact("x:OtherAssets", 645.0),
        _fact("x:Prepaid", 294.0, "before"),
        _fact("x:NotOnThePage", 5.0),
    ]
    assert _values(facts) == {"Q1": 869.0, "before": 294.0}


def test_a_member_under_another_one_is_already_in_it():
    printed = {PLACE: {"x:All": None, "x:Part": "x:All", "x:Deep": "x:Part"}}
    assert _values([_fact("x:All", 10.0), _fact("x:Deep", 4.0)], printed) == {"Q1": 10}
    assert _values([_fact("x:Deep", 4.0)], printed) == {"Q1": 4.0}


def test_two_ways_to_split_or_other_entities_are_no_sum():
    segment = "us-gaap:StatementBusinessSegmentsAxis"
    both = {**PRINTED, segment: {"x:Apps": None}}
    split_twice = [_fact("x:Prepaid", 1.0), _fact("x:Apps", 1.0, axis=segment)]
    assert _values(split_twice, both) == {}
    entity = "dei:LegalEntityAxis"
    assert _values([_fact("x:Sub", 1.0, axis=entity)], {entity: {"x:Sub": None}}) == {}
    two_axes = MemberFact("Q1", {PLACE: "x:Prepaid", segment: "x:Apps"}, 1.0)
    assert _values([two_axes], both) == {}
