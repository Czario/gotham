"""The proof found in a balance sheet note reaches the save step (D-278)."""

from gotham.infrastructure.xbrl.parser_models import FinancialLineItem
from gotham.infrastructure.xbrl.statement_processor import (
    EnhancedFinancialStatementProcessor,
)


def _line(name, value, calculations=None, children=()):
    return FinancialLineItem(
        concept_name=name,
        label=name,
        value=value,
        unit_id="usd",
        context_id="c",
        period="2021-12-31",
        level=0,
        order=1.0,
        abstract=False,
        children=list(children),
        calculations=calculations or {},
    )


def test_a_proven_part_of_a_balance_sheet_line_keeps_its_line():
    proof = {"concept": "x:Total", "weight": 1.0, "source": "note_components"}
    link = {"concept": "x:Total", "weight": 1.0}
    total = _line(
        "x:Total",
        10.0,
        children=[
            _line("x:Part", 7.0, {"summation_parents": [link, proof]}),
            _line("x:Face", 3.0, {"summation_parents": [link]}),
        ],
    )
    processor = EnhancedFinancialStatementProcessor()
    flat = processor._convert_arelle_hierarchy_to_flat_list([total], "balance_sheet")
    found = {d["concept"]: d.get("note_parent") for d in flat}
    assert found == {"x:Total": None, "x:Part": "x:Total", "x:Face": None}
