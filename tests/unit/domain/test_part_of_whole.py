"""A line is not broken down into the total it belongs to (D-284)."""

from gotham.domain.statements.components import decompose

DAY = "2022-06-30"
CASH = {DAY: 12681.0}
NOTE = {
    "total": {DAY: 41286.0},
    "restricted": {DAY: 797.0},
    "debt": {DAY: 27683.0},
    "equity": {DAY: 125.0},
}
ASSETS = dict.fromkeys(NOTE, "debit")


def test_cash_is_a_part_of_the_total_not_the_other_way_round():
    assert decompose(CASH, NOTE)  # it adds up
    assert decompose(CASH, NOTE, side="debit", kinds=ASSETS) == []


def test_a_real_breakdown_of_the_same_note_is_found():
    found = decompose({DAY: 27808.0}, NOTE, side="debit", kinds=ASSETS)
    assert [(k, s) for k, s, _ in found] == [("debt", 1), ("equity", 1)]


def test_what_reduces_an_asset_is_still_taken_off():
    parts = {"gross": {DAY: 100.0}, "worn": {DAY: 30.0}, "impaired": {DAY: 5.0}}
    kinds = {"gross": "debit", "worn": "credit", "impaired": "credit"}
    found = decompose({DAY: 65.0}, parts, side="debit", kinds=kinds)
    assert [(k, s) for k, s, _ in found] == [
        ("gross", 1),
        ("worn", -1),
        ("impaired", -1),
    ]
    one = {"gross": {DAY: 100.0}, "current": {DAY: 35.0}}
    pair = decompose(
        {DAY: 65.0}, one, side="credit", kinds=dict.fromkeys(one, "credit")
    )
    assert [(k, s) for k, s, _ in pair] == [("gross", 1), ("current", -1)]


def test_accumulated_amortization_is_not_gross_less_net():
    """D-301: the equation of the net amount, read from the other side."""
    parts = {"gross": {DAY: 100.0}, "net": {DAY: 60.0}}
    kinds = dict.fromkeys(parts, "debit")
    assert decompose({DAY: 40.0}, parts, side="credit", kinds=kinds) == []
    assert decompose({DAY: 40.0}, parts)
