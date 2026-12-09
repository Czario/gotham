"""D-171: untagged statement rows with a value are saved as ``custom:<Label>``;
rows without a value are never written, except grouping headers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gotham.domain.statements.valued_rows import rows_to_write
from gotham.infrastructure.xbrl.untagged_rows import find_untagged_statement_rows

HTML = """
<table>
  <tr><td>Revenue</td><td>$</td>
      <td><ix:nonFraction name="us-gaap:Revenues" contextRef="cur" scale="3">1,000</ix:nonFraction></td>
      <td><ix:nonFraction name="us-gaap:Revenues" contextRef="prior" scale="3">900</ix:nonFraction></td></tr>
  <tr><td>Cost of revenue</td><td></td>
      <td><ix:nonFraction name="us-gaap:CostOfRevenue" contextRef="cur" scale="3">400</ix:nonFraction></td>
      <td><ix:nonFraction name="us-gaap:CostOfRevenue" contextRef="prior" scale="3">350</ix:nonFraction></td></tr>
  <tr><td>Other operating items, net</td><td>(</td><td>25</td><td>20</td></tr>
  <tr><td>Operating expenses:</td><td></td><td></td><td></td></tr>
  <tr><td>Memo line with no amount</td><td></td><td>—x</td><td></td></tr>
  <tr><td>Net income</td><td></td>
      <td><ix:nonFraction name="us-gaap:NetIncomeLoss" contextRef="cur" scale="3">575</ix:nonFraction></td>
      <td><ix:nonFraction name="us-gaap:NetIncomeLoss" contextRef="prior" scale="3">530</ix:nonFraction></td></tr>
</table>
"""
TAGGED = [
    ("us-gaap:Revenues", "cur"),
    ("us-gaap:CostOfRevenue", "cur"),
    ("us-gaap:NetIncomeLoss", "cur"),
]


def test_reader_finds_untagged_rows_with_a_value_only():
    rows = find_untagged_statement_rows(
        HTML.replace("<td>(</td><td>25</td>", "<td>(</td><td>25)</td>"), TAGGED
    )
    assert [r["label"] for r in rows] == ["Other operating items, net"]
    row = rows[0]
    assert (
        row["value"] == -25_000
    )  # parenthesis split over cells, scale from tagged cells
    assert row["context_id"] == "cur"
    assert row["after_concept"] == "us-gaap:CostOfRevenue"
    assert row["before_concept"] == "us-gaap:NetIncomeLoss"


def test_reader_needs_the_statements_own_facts():
    assert find_untagged_statement_rows(HTML, [("us-gaap:Other", "cur")]) == []


def _bundle(statement_type="income", form_type="10-K", quarter=None):
    def item(concept, value, order):
        return {
            "concept": concept,
            "label": concept.split(":")[1],
            "value": value,
            "context_id": "cur",
            "order": order,
            "level": 1,
            "parent_concept": None,
            "period": "2024-01-01 to 2024-12-31",
        }

    return SimpleNamespace(
        statement_type=statement_type,
        form_type=form_type,
        reporting_period={"end_date": "2024-12-31", "quarter": quarter},
        concepts=[
            item("us-gaap:Revenues", 1_000_000, 1),
            item("us-gaap:CostOfRevenue", 400_000, 2),
            item("us-gaap:NetIncomeLoss", 575_000, 3),
        ],
    )


@pytest.fixture
def reader(monkeypatch):
    import gotham.application.filings.steps.normalize as norm

    rows = [
        {
            "label": "Other operating items, net",
            "value": -25_000.0,
            "context_id": "cur",
            "after_concept": "us-gaap:CostOfRevenue",
            "before_concept": "us-gaap:NetIncomeLoss",
        }
    ]
    monkeypatch.setattr(
        norm,
        "sec_sources",
        lambda: SimpleNamespace(
            untagged_statement_rows=lambda html, tagged: list(rows)
        ),
    )
    return norm, rows


def test_an_untagged_row_becomes_a_custom_line_item(reader):
    norm, _rows = reader
    bundle = _bundle()
    assert norm._add_untagged_rows([bundle], "<ix:nonFraction>") == 1
    added = bundle.concepts[-1]
    assert added["concept"] == "custom:OtherOperatingItemsNet"
    assert added["value"] == -25_000.0
    assert added["context_id"] == "cur"
    assert added["source"] == "html_untagged_row"
    assert added["order"] == 2.5  # right after the row above it


def test_a_row_already_in_the_statement_is_not_added_twice(reader):
    norm, rows = reader
    rows[0]["label"] = "Cost of revenue"
    bundle = _bundle()
    bundle.concepts[1]["label"] = "Cost of revenue"
    assert norm._add_untagged_rows([bundle], "x") == 0


def test_year_to_date_cash_flow_rows_are_left_out(reader):
    norm, _rows = reader
    bundle = _bundle("cashflow", "10-Q", quarter=2)
    bundle.reporting_period = {
        "end_date": "2024-06-30",
        "quarter": 2,
        "fiscal_year": 2024,
    }
    assert norm._add_untagged_rows([bundle], "x") == 0


def test_rows_without_a_value_are_not_written_but_headers_are():
    items = [
        {
            "concept": "custom:RevenueProductSegmentation",
            "abstract": True,
            "value": None,
        },
        {"concept": "us-gaap:Revenues", "value": 10},
        {"concept": "us-gaap:EmptyLine", "value": None},
        {"concept": "us-gaap:Parent", "value": None},
        {"concept": "us-gaap:Child", "value": 5, "parent_concept": "us-gaap:Parent"},
        {
            "concept": "us-gaap:SegmentOnly",
            "value": None,
            "dimensional_facts": [{"value": 3}],
        },
        {"concept": "us-gaap:PriorOnly", "value": None},
    ]
    comparative = [{"concepts": [{"concept": "us-gaap:PriorOnly", "value": 7}]}]
    kept, dropped = rows_to_write(items, comparative)
    assert dropped == ["us-gaap:EmptyLine"]
    assert [i["concept"] for i in kept] == [
        "custom:RevenueProductSegmentation",
        "us-gaap:Revenues",
        "us-gaap:Parent",  # groups a valued child
        "us-gaap:Child",
        "us-gaap:SegmentOnly",
        "us-gaap:PriorOnly",
    ]
