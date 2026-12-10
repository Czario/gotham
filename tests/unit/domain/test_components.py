"""Note lines that make up a statement line (D-204)."""

from gotham.domain.statements.components import reconcile_components


def test_gross_less_accumulated_depreciation_makes_the_net_line():
    cands = [("gross", 9562.0), ("accumulated", 3957.0), ("other", 11.0)]
    assert reconcile_components(5605.0, cands) == [("gross", 1), ("accumulated", -1)]


def test_parts_that_add_up_are_found():
    cands = [("a", 100.0), ("b", 250.0), ("c", 50.0)]
    assert reconcile_components(400.0, cands) == [("a", 1), ("b", 1), ("c", 1)]


def test_a_line_that_only_sits_beside_the_total_is_not_taken():
    assert reconcile_components(5605.0, [("x", 9562.0), ("y", 123.0)]) is None


def test_one_candidate_alone_is_never_enough():
    assert reconcile_components(5.0, [("x", 5.0)]) is None
