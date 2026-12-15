"""Note lines that make up an income statement line (D-215), on made-up numbers."""

from gotham.domain.statements.components import (
    decompose,
    is_income_result,
    is_reconciliation_concept,
    latest_reported_period,
    note_parent,
)

Y2, Y1, Y0 = ("2025", "2025s"), ("2024", "2024s"), ("2023", "2023s")


def _names(parts):
    return {name: sign for name, sign, _ in parts}


def test_tax_splits_into_current_and_deferred_with_their_own_parts():
    tax = {Y2: 120.0, Y1: 90.0}
    parts = {
        "Current": {Y2: 100.0, Y1: 80.0},
        "Deferred": {Y2: 20.0, Y1: 10.0},
        "CurrentFederal": {Y2: 70.0, Y1: 55.0},
        "CurrentForeign": {Y2: 30.0, Y1: 25.0},
    }
    got = decompose(tax, parts, min_dates=2)
    assert _names(got) == {"Current": 1, "Deferred": 1}
    current = next(subs for name, _, subs in got if name == "Current")
    assert _names(current) == {"CurrentFederal": 1, "CurrentForeign": 1}


def test_a_total_is_never_read_as_part_of_its_own_component():
    # federal = total - state also adds up; the XBRL balance rules it out
    federal = {Y2: 70.0, Y1: 55.0}
    parts = {"Total": {Y2: 100.0, Y1: 80.0}, "State": {Y2: 30.0, Y1: 25.0}}
    assert decompose(federal, parts, min_dates=2)
    debit = {"Total": "debit", "State": "debit"}
    assert decompose(federal, parts, min_dates=2, balances=debit, side="debit") == []


def test_an_expense_is_taken_off_an_income_line():
    other = {Y2: 45.0, Y1: 36.0}
    parts = {"Interest": {Y2: 50.0, Y1: 40.0}, "Expense": {Y2: 5.0, Y1: 4.0}}
    got = decompose(
        other,
        parts,
        min_dates=2,
        balances={"Interest": "credit", "Expense": "debit"},
        side="credit",
    )
    assert _names(got) == {"Interest": 1, "Expense": -1}


def test_a_chance_match_in_one_period_does_not_stop_the_search():
    total = {Y2: 100.0, Y1: 200.0}
    parts = {
        "ChanceA": {Y2: 40.0, Y1: 1.0},
        "ChanceB": {Y2: 60.0, Y1: 2.0},
        "RealA": {Y2: 30.0, Y1: 150.0},
        "RealB": {Y2: 70.0, Y1: 50.0},
    }
    assert _names(decompose(total, parts, min_dates=2)) == {"RealA": 1, "RealB": 1}


def test_one_period_is_not_enough_on_the_income_statement():
    parts = {"A": {Y2: 40.0}, "B": {Y2: 60.0}}
    assert decompose({Y2: 100.0}, parts, min_dates=2) == []


def test_periods_without_parts_are_left_out_and_a_stale_note_is_refused():
    line = {Y2: 3.0, Y1: 2.0, Y0: 1.0}
    parts = {"A": {Y2: 1.0, Y1: 1.0}, "B": {Y2: 2.0, Y1: 1.0}}
    assert set(latest_reported_period(line, parts)) == {Y2, Y1}
    old = {"A": {Y1: 1.0}, "B": {Y1: 1.0}}
    assert latest_reported_period(line, old) == {}


def test_reconciliations_and_result_lines_are_recognised():
    assert is_reconciliation_concept(
        "us-gaap:IncomeTaxReconciliationForeignIncomeTaxRateDifferential"
    )
    assert not is_reconciliation_concept("us-gaap:CurrentIncomeTaxExpenseBenefit")
    assert is_income_result("us-gaap:OperatingIncomeLoss")
    assert is_income_result("us-gaap:NetIncomeLoss")
    assert not is_income_result("us-gaap:IncomeTaxExpenseBenefit")


def test_the_line_a_part_belongs_to_is_read_from_its_calculations():
    proven = {"concept": "x:Tax", "weight": 1.0, "source": "note_components"}
    filed = {"concept": "x:NetIncome", "weight": -1.0}
    assert note_parent({"summation_parents": [filed, proven]}) == "x:Tax"
    assert note_parent({"summation_parents": [filed]}) is None
    assert note_parent(None) is None
