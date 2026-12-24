"""Members left behind by the line they break down (D-315)."""

from gotham.domain.concepts.lost_members import plan_lost_members


def _row(name, path, of=None):
    return {
        "_id": name,
        "concept": f"x:{name}",
        "path": path,
        "dimension_concept": bool(of),
        "concept_name": f"x:{of}" if of else None,
    }


def test_a_member_follows_its_line():
    rows = [
        _row("Other", "105"),
        _row("Interest", "105.002"),
        _row("First", "105.002.001", of="Interest"),
        _row("Corporate", "006.001.001", of="Interest"),
    ]
    assert plan_lost_members(rows) == {"Corporate": {"path": "105.002.002"}}


def test_a_member_with_a_row_above_it_or_no_single_line_stays():
    header = _row("Header", "006.001")
    interest = _row("Interest", "105.002")
    lost = _row("Corporate", "006.001.001", of="Interest")
    assert plan_lost_members([header, interest, lost]) == {}
    twice = {**interest, "_id": "again", "path": "107"}
    assert plan_lost_members([interest, twice, lost]) == {}


def test_a_moved_member_does_not_take_the_place_others_look_for():
    rows = [
        _row("Sales", "001"),
        _row("Product", "001.001"),
        _row("Japan", "001.002.001", of="Sales"),
        _row("Korea", "001.002.002", of="Sales"),
    ]
    assert plan_lost_members(rows) == {
        "Japan": {"path": "001.003"},
        "Korea": {"path": "001.004"},
    }


def test_a_member_of_a_tag_the_standard_replaced_follows_the_new_one():
    sales = {
        **_row("Sales", "001"),
        "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
    }
    japan = {
        **_row("Japan", "001.002.001", of="Sales"),
        "concept_name": "us-gaap:SalesRevenueNet",
    }
    assert plan_lost_members([sales, japan]) == {"Japan": {"path": "001.003"}}
    also = {**_row("Total", "002"), "concept": "us-gaap:Revenues"}
    assert plan_lost_members([sales, also, japan]) == {}


def test_the_parts_of_a_moved_member_go_with_it():
    rows = [
        _row("Sales", "001"),
        _row("Asia", "001.002.001", of="Sales"),
        _row("Japan", "001.002.001.001", of="Sales"),
    ]
    assert plan_lost_members(rows) == {
        "Asia": {"path": "001.003"},
        "Japan": {"path": "001.003.001"},
    }
