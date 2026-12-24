"""What a section's total proves about its lines (D-292 to D-297)."""

from gotham.domain.statements.section_totals import (
    Statement,
    counted_twice,
    is_deduction,
    lines_to_lift,
    missing_lines,
    missing_subtotals,
    replaced_in_the_year,
    restated_in_part,
    restated_rests,
    wrong_signs,
)

M = 1e6


def _statement(**rows):
    """``name=(path, {year: millions})``."""
    return Statement(
        {name: path for name, (path, _) in rows.items()},
        {name: {y: v * M for y, v in by.items()} for name, (_, by) in rows.items()},
    )


def _assets(goodwill_inside):
    return _statement(
        total=("1", {1: 1500, 2: 900, 3: 1000}),
        plant=("1.1", {1: 100, 2: 200, 3: 300}),
        combined=("1.2", {1: 1400}),
        goodwill=("1.2.1", {**goodwill_inside, 2: 600, 3: 550}),
        patents=("1.3", {2: 100, 3: 150}),
    )


def test_a_part_that_became_a_line_of_its_own_moves_next_to_the_old_line():
    assert lines_to_lift(_assets({})) == {"goodwill": ("combined", set())}
    # in year 1 the combined line has it: the figure goes, the line moves
    assert lines_to_lift(_assets({1: 590})) == {"goodwill": ("combined", {1})}


def test_a_real_part_stays_where_it_is():
    found = lines_to_lift(
        _statement(
            total=("1", {1: 100, 2: 100}),
            plant=("1.1", {1: 60, 2: 60}),
            net=("1.2", {1: 40, 2: 40}),
            gross=("1.2.1", {1: 55, 2: 55}),
        )
    )
    assert found == {}


def _liabilities(**more):
    rows = {
        "total": ("2", {1: 100, 2: 110, 3: 160}),
        "debt": ("2.1", {1: 70, 2: 75, 3: 100}),
        "other": ("2.2", {1: 30, 2: 35}),
        "taxes": ("2.2.1", {1: 20, 2: 25, 3: 45}),
        "rest": ("2.2.2", {1: 10, 2: 10, 3: 15}),
    }
    return _statement(**{**rows, **more})


def test_a_subtotal_the_filer_no_longer_prints_is_the_sum_of_its_lines():
    found = missing_subtotals(_liabilities())
    assert found == {("other", 3): {"taxes": 45 * M, "rest": 15 * M}}
    assert missing_subtotals(_liabilities(), closed=[("other", 3)]) == {}


def test_one_part_alone_is_not_the_subtotal():
    # the other part is a line of the section now
    found = missing_subtotals(
        _liabilities(rest=("2.2.2", {1: 10, 2: 10}), leases=("2.3", {3: 15}))
    )
    assert found == {}


def test_a_figure_from_a_later_note_is_not_counted_twice():
    lines = {"plant": 2391 * M, "combined": 1388 * M, "other": 57 * M}
    total = 3836 * M
    filled = {**lines, "goodwill": 587 * M}
    assert counted_twice(total, filled, ["goodwill"]) == {"goodwill"}
    assert counted_twice(total, filled, []) == set()
    # without it the lines do not add up either: nothing is proven
    assert counted_twice(total + 9 * M, filled, ["goodwill"]) == set()


def test_the_line_a_fourth_quarter_lacks():
    have = [-60 * M, -20 * M]
    assert missing_lines(-55 * M, have, {"sale": 25 * M, "memo": 7 * M}) == {"sale"}
    assert missing_lines(-80 * M, have, {"sale": 25 * M}) == set()
    assert missing_lines(-50 * M, have, {"sale": 25 * M}) == set()


def _patents(turned):
    return _statement(
        net=("1", {1: 80, 2: 70, 3: 60}),
        gross=("1.1", {1: 100, 2: 100, 3: 100}),
        worn=("1.2", {1: -20, 2: -30, 3: turned}),
    )


def test_a_deduction_stored_as_an_addition_is_turned():
    assert wrong_signs(_patents(40), ["worn"]) == {("worn", 3)}
    assert wrong_signs(_patents(41 * 2), ["worn"]) == set()
    assert wrong_signs(_patents(40), []) == set()  # no deduction by its name


def test_deductions_are_known_by_their_name():
    assert is_deduction("FiniteLivedIntangibleAssetsAccumulatedAmortization")
    assert is_deduction("TreasuryStockValue")
    assert not is_deduction("AccountsReceivableNetCurrent")
    assert not is_deduction("AccumulatedOtherComprehensiveIncomeLossNetOfTax")


def test_a_calculated_rest_follows_its_restated_total():
    figures = {
        "Assets": 52262 * M,
        "AssetsCurrent": 23812 * M,
        "AssetsNoncurrent": 28263 * M,
    }
    lines = {"AssetsNoncurrent": [6467 * M, 18029 * M, 886 * M, 3067 * M]}
    assert restated_rests(figures, lines) == {"AssetsNoncurrent": 28450 * M}
    # the lines still say the old total: current assets were restated too
    old = {"AssetsNoncurrent": [6467 * M, 18029 * M, 700 * M, 3067 * M]}
    assert restated_rests(figures, old) == {}


def test_the_fewest_open_lines_that_explain_a_fourth_quarter():
    """D-302: two of the amounts only moved between two lines, and are not needed."""
    have = [12707 * M]
    opened = {"other": 463 * M, "charges": 1341 * M, "from": -90 * M, "to": 90 * M}
    assert missing_lines(14511 * M, have, opened) == {"other", "charges"}
    # 5 is one line or another: nothing is proven
    assert missing_lines(15 * M, [10 * M], {"a": 5 * M, "b": 5 * M}) == set()


def test_two_chances_do_not_outvote_the_periods_a_part_was_inside():
    """D-310: a debt note equals the line above it, and that line lacks two periods."""
    years = range(1, 9)
    found = lines_to_lift(
        Statement(
            {"top": "1", "other": "1.1", "above": "1.2", "note": "1.2.1"},
            {
                "top": {y: 100 * y + 7 for y in years},
                "other": {y: 7 for y in years},
                "above": {y: 100 * y for y in years if y > 2},
                "note": {y: 100 * y for y in years},
            },
        )
    )
    assert found == {}


def test_a_new_line_gives_back_what_the_lines_it_replaced_had_before():
    """D-311: the half year of two merged lines was stored as the second quarter."""
    now = {"securities": 26563, "equity": -42404, "other": -15, "plant": -2677}
    before = {"sales": 25, "maturities": 1946, "old equity": -18582, "plant": -1757}
    total = sum(now.values()) - 25 - 1946 + 18582
    assert replaced_in_the_year(total, now, before) == {
        "securities": {"sales": 25, "maturities": 1946},
        "equity": {"old equity": -18582},
    }
    # the section adds up as it is, or not with this either: nothing is proven
    assert replaced_in_the_year(sum(now.values()), now, before) == {}
    assert replaced_in_the_year(total + 500, now, before) == {}
    # two new lines that could have taken it
    assert replaced_in_the_year(total, {**now, "other": -19000}, before) == {}


def test_a_line_the_total_needs_beside_the_row_above_it_is_lifted():
    """D-317: equity securities stood under prepaid expenses, which has its own figure."""
    years = (1, 2, 3)
    lines = Statement(
        {"top": "1", "cash": "1.1", "prepaid": "1.2", "equity": "1.2.1"},
        {
            "top": {y: 50 * y + 3 for y in years},
            "cash": {y: 10 * y for y in years},
            "prepaid": {y: 3 for y in years},
            "equity": {y: 40 * y for y in years},
        },
    )
    assert lines_to_lift(lines) == {"equity": ("prepaid", set())}
    lines.figures["top"].update({y: 10 * y + 3 for y in years})
    assert lines_to_lift(lines) == {}


def test_a_debt_outside_the_liabilities_is_lifted_out_of_them():
    """D-319: convertible debt between liabilities and equity stood two rows too deep."""
    lines = Statement(
        {"all": "2", "debts": "2.1", "long": "2.1.2", "note": "2.1.2.6", "own": "2.2"}
        | {"short": "2.1.1", "other": "2.1.2.1"},
        {
            "all": {1: 7370, 2: 9841, 3: 7201},
            "debts": {1: 2814, 2: 4048, 3: 2783},
            "short": {1: 2351, 2: 1788, 3: 896},
            "long": {1: 463, 2: 2260, 3: 1887},
            "other": {1: 463, 2: 2260, 3: 1887},
            "note": {1: 87, 2: 31, 3: 0},
            "own": {1: 4469, 2: 5762, 3: 4418},
        },
    )
    assert lines_to_lift(lines) == {"note": ("debts", {3})}


def test_a_quarter_restated_without_the_first_one_goes_back():
    """D-320: "other" of the half year lost 456, the first quarter kept it."""
    now = {"purchases": -2542, "plant": -289, "other": 242, "maturities": 2599}
    filed = {"other": -214}
    assert restated_in_part(-446, now, filed) == {"other"}
    # it adds up as it is, or not with the filed figure either
    assert restated_in_part(10, now, filed) == set()
    assert restated_in_part(-900, now, filed) == set()
    # one restated line is enough: the others keep the newest figure
    both = {**filed, "plant": -300}
    assert restated_in_part(-446, now, both) == {"other"}
