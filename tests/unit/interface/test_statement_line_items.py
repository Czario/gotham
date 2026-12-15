"""The statement builder keeps what the parser proved about a note line (D-220)."""

import pytest

pytest.importorskip("arelle")

from gotham.infrastructure.xbrl.parser import FinancialLineItem  # noqa: E402
from gotham.interface.cli.scraper_statements import StatementMixin  # noqa: E402


@pytest.mark.parametrize("wrap", [list, lambda items: {"hierarchy": list(items)}])
def test_the_proven_parent_reaches_the_line_item(wrap):
    parent = {"concept": "x:Pretax", "weight": 1.0, "source": "note_components"}
    line = FinancialLineItem(
        concept_name="x:Domestic",
        label="Domestic",
        value=1.0,
        context_id="c",
        unit_id="usd",
        period="",
        level=0,
        order=1.0,
        abstract=False,
    )
    line.calculations = {"summation_parents": [parent]}
    (item,) = StatementMixin._extract_line_items_from_hierarchy(None, wrap([line]))
    assert item["note_parent"] == "x:Pretax"
