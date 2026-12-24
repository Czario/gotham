"""Tests for XBRL cross-tag Revenue/Cost-of-Revenue harvesting and AI HTML breakdown recovery."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from gotham.harness.models.messages import AIMessage

from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor
from gotham.domain.statements.models import StatementBundle
from gotham.application.filings.pipeline import build_filing_graph
from gotham.application.filings.agents.breakdowns.agent import (
    make_revenue_cost_breakdown_node,
)


class _QName:
    def __init__(self, text: str):
        self.text = text
        self.localName = text.split(":")[-1]

    def __str__(self) -> str:
        return self.text


def _fake_xbrl_fact(qname_str: str, axis_local: str, member_qname: str, value: float):
    qname = _QName(qname_str)
    ax_q = _QName(f"srt:{axis_local}")
    mem_q = _QName(member_qname)
    dim_val = SimpleNamespace(isExplicit=True, isTyped=False, memberQname=mem_q)
    ctx = SimpleNamespace(
        qnameDims={ax_q: dim_val},
        isStartEndPeriod=True,
        isInstantPeriod=False,
        startDatetime="2025-09-28",
        endDatetime="2026-09-26",
    )
    return SimpleNamespace(
        concept=SimpleNamespace(qname=qname),
        context=ctx,
        contextID=f"c-{member_qname}",
        unit=None,
        unitID="USD",
        effectiveValue=str(value),
        xValue=value,
        decimals="-6",
        id=f"f-{member_qname}",
    )


def test_xbrl_cross_tag_harvester_merges_sibling_revenue_and_cost_dimensions():
    parser = FlexibleXBRLExtractor.__new__(FlexibleXBRLExtractor)
    parser._filter_facts_to_primary_period = lambda facts, model: list(facts)
    parser._extract_dimensional_facts = lambda facts: [
        {
            "value": float(f.xValue),
            "dimensions": {
                next(iter(f.context.qnameDims.keys())).localName: next(
                    iter(f.context.qnameDims.values())
                ).memberQname.localName
            },
            "dimension_details": {
                next(iter(f.context.qnameDims.keys())).localName: {
                    "member_qname": str(
                        next(iter(f.context.qnameDims.values())).memberQname
                    ),
                    "member_local_name": next(
                        iter(f.context.qnameDims.values())
                    ).memberQname.localName,
                }
            },
            "period": "2025-09-28 to 2026-09-26",
        }
        for f in facts
    ]

    model = SimpleNamespace(
        facts=[
            # Sibling revenue disaggregation facts (different tag than income statement's us-gaap:Revenues)
            _fake_xbrl_fact(
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                "ProductOrServiceAxis",
                "aapl:IPhoneMember",
                200_000.0,
            ),
            _fake_xbrl_fact(
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                "ProductOrServiceAxis",
                "aapl:ServicesMember",
                96_000.0,
            ),
            _fake_xbrl_fact(
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                "StatementGeographicalAxis",
                "aapl:AmericasMember",
                167_000.0,
            ),
            # Sibling cost of revenue breakdown facts
            _fake_xbrl_fact(
                "us-gaap:CostOfGoodsAndServicesSold",
                "ProductOrServiceAxis",
                "aapl:ProductsMember",
                180_000.0,
            ),
            _fake_xbrl_fact(
                "us-gaap:CostOfGoodsAndServicesSold",
                "ProductOrServiceAxis",
                "aapl:ServicesMember",
                25_000.0,
            ),
        ]
    )

    # Existing Revenue already has IPhoneMember; harvester should add ServicesMember + AmericasMember without duplicating IPhoneMember
    existing_rev_dims = [
        {
            "value": 200_000.0,
            "dimensions": {"ProductOrServiceAxis": "IPhoneMember"},
            "dimension_details": {
                "ProductOrServiceAxis": {
                    "member_qname": "aapl:IPhoneMember",
                    "member_local_name": "IPhoneMember",
                }
            },
        }
    ]
    merged_rev = parser._harvest_sibling_revenue_cost_dimensions(
        model, "us-gaap:Revenues", "Total net sales", existing_rev_dims
    )
    rev_members = [
        next(iter(d["dimension_details"].values()))["member_qname"] for d in merged_rev
    ]
    assert rev_members == [
        "aapl:IPhoneMember",
        "aapl:ServicesMember",
        "aapl:AmericasMember",
    ]
    assert merged_rev[1]["concept_name"] == "us-gaap:Revenues"
    assert merged_rev[1]["source"] == "xbrl_sibling_disaggregation"

    # Cost of Revenue has 0 existing dims; harvester should recover both sibling CostOfGoodsAndServicesSold dims
    merged_cost = parser._harvest_sibling_revenue_cost_dimensions(
        model, "us-gaap:CostOfRevenue", "Cost of revenue", []
    )
    cost_members = [
        next(iter(d["dimension_details"].values()))["member_qname"] for d in merged_cost
    ]
    assert cost_members == ["aapl:ProductsMember", "aapl:ServicesMember"]
    assert all(d["concept_name"] == "us-gaap:CostOfRevenue" for d in merged_cost)


class _StubBreakdownLLM:
    def __init__(self, calls_step1):
        self.calls_step1 = calls_step1
        self.step = 0

    def bind_tools(self, tools):
        self.tools = tools
        return self

    def invoke(self, messages):
        self.step += 1
        if self.step == 1:
            return AIMessage(content="", tool_calls=self.calls_step1)
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "finalize_breakdown_recovery",
                    "args": {"result_json": json.dumps({"done": True})},
                    "id": "fin1",
                }
            ],
        )


def _income_bundle(rev_dims=None, cost_dims=None):
    rev_item = {
        "concept": "us-gaap:Revenues",
        "label": "Total net sales",
        "value": 100_000_000.0,
        "period": "2026-06-27",
        "unit": "USD",
        "dimensional_facts": list(rev_dims or []),
    }
    cost_item = {
        "concept": "us-gaap:CostOfRevenue",
        "label": "Total cost of sales",
        "value": -60_000_000.0,
        "period": "2026-06-27",
        "unit": "USD",
        "dimensional_facts": list(cost_dims or []),
    }
    return StatementBundle(
        company_cik="0000320193",
        statement_type="income",
        form_type="10-Q",
        accession_number="0000320193-26-000020",
        reporting_period={
            "fiscal_year": 2026,
            "quarter": 3,
            "period_date": "2026-06-27",
        },
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=[rev_item, cost_item],
        dimensional_concepts=[],
    )


def test_breakdown_node_recovers_missing_revenue_and_cost_breakdowns_from_html():
    stored_dims = [
        {
            "concept": "aapl:IPhoneMember",
            "label": "iPhone",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.001",
            "dimension_concept": True,
        },
        {
            "concept": "aapl:ServicesMember",
            "label": "Services",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.002",
            "dimension_concept": True,
        },
        {
            "concept": "aapl:ProductsMember",
            "label": "Products",
            "parent_concept": "us-gaap:CostOfRevenue",
            "path": "002.001.001",
            "dimension_concept": True,
        },
        {
            "concept": "aapl:ServicesMember",
            "label": "Services",
            "parent_concept": "us-gaap:CostOfRevenue",
            "path": "002.001.002",
            "dimension_concept": True,
        },
    ]
    repo = MagicMock()
    repo.collection.find.return_value = stored_dims
    norm_service = MagicMock()
    norm_service._get_concept_repo_by_form_type.return_value = repo

    # XBRL already extracted iPhone under Revenue, but missed Services under Revenue AND both Cost of Revenue dims!
    bundle = _income_bundle(
        rev_dims=[
            {
                "value": 60_000_000.0,
                "dimension_details": {
                    "ProductOrServiceAxis": {
                        "member_qname": "aapl:IPhoneMember",
                        "member_label": "iPhone",
                    }
                },
            }
        ],
        cost_dims=[],
    )
    html = """
    <html><body>
      <h3>Disaggregation of Revenue</h3>
      <table><tr><th>Category</th><th>Q3 2026</th></tr>
        <tr><td>iPhone</td><td>60</td></tr>
        <tr><td>Services</td><td>40</td></tr>
      </table>
      <h3>Cost of Sales by Category</h3>
      <table><tr><th>Category</th><th>Q3 2026</th></tr>
        <tr><td>Products</td><td>45</td></tr>
        <tr><td>Services</td><td>(15)</td></tr>
      </table>
    </body></html>
    """
    llm = _StubBreakdownLLM(
        [
            {
                "name": "submit_breakdown_rows",
                "args": {
                    "parent_role": "revenue",
                    "segment_type": "product_service",
                    "unit_multiplier": 1_000_000.0,
                    "rows_json": json.dumps(
                        [
                            {
                                "member": "aapl:IPhoneMember",
                                "label": "iPhone",
                                "value": 60,
                            },  # already extracted -> skipped
                            {
                                "member": "aapl:ServicesMember",
                                "label": "Services",
                                "value": 40,
                            },
                        ]
                    ),
                },
                "id": "r1",
            },
            {
                "name": "submit_breakdown_rows",
                "args": {
                    "parent_role": "cost_of_revenue",
                    "segment_type": "product_service",
                    "unit_multiplier": 1_000_000.0,
                    "rows_json": json.dumps(
                        [
                            {
                                "member": "aapl:ProductsMember",
                                "label": "Products",
                                "value": 45,
                            },
                            {
                                "member": "aapl:ServicesMember",
                                "label": "Services",
                                "value": -15,
                            },
                        ]
                    ),
                },
                "id": "r2",
            },
        ]
    )

    node = make_revenue_cost_breakdown_node(norm_service, chat_llm=llm)
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "form_type": "10-Q",
            "html_text": html,
            "bundles": [bundle],
        }
    )

    assert (
        len(out["recovered_breakdowns"]) == 3
    )  # Services (rev) + Products & Services (cost)
    rev_item, cost_item = bundle.concepts[0], bundle.concepts[1]
    assert (
        len(rev_item["dimensional_facts"]) == 2
    )  # iPhone + recovered Services (no duplicate)
    assert rev_item["dimensional_facts"][1]["value"] == 40_000_000.0
    assert len(cost_item["dimensional_facts"]) == 2
    # Each row keeps its own sign, even when it differs from the parent.
    assert [d["value"] for d in cost_item["dimensional_facts"]] == [
        45_000_000.0,
        -15_000_000.0,
    ]
    assert len(bundle.dimensional_concepts) == 3


@pytest.mark.parametrize("multiplier", [-1.0, 0.0, float("inf")])
def test_breakdown_node_rejects_nonpositive_or_nonfinite_multiplier(multiplier):
    repo = MagicMock()
    repo.collection.find.return_value = [
        {
            "concept": "aapl:ProductsMember",
            "label": "Products",
            "parent_concept": "us-gaap:CostOfRevenue",
            "path": "002.001.001",
            "dimension_concept": True,
        }
    ]
    norm_service = MagicMock()
    norm_service._get_concept_repo_by_form_type.return_value = repo
    bundle = _income_bundle()
    llm = _StubBreakdownLLM(
        [
            {
                "name": "submit_breakdown_rows",
                "args": {
                    "parent_role": "cost_of_revenue",
                    "unit_multiplier": multiplier,
                    "rows_json": json.dumps([{"label": "Products", "value": 45}]),
                },
                "id": "invalid-scale",
            }
        ]
    )
    html = (
        "<h3>Cost of Sales by Category</h3>"
        "<table><tr><th>Category</th><th>Q3 2026</th></tr>"
        "<tr><td>Products</td><td>45</td></tr></table>"
    )
    out = make_revenue_cost_breakdown_node(norm_service, chat_llm=llm)(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "form_type": "10-Q",
            "html_text": html,
            "bundles": [bundle],
        }
    )
    assert llm.step > 0
    submit = next(tool for tool in llm.tools if tool.name == "submit_breakdown_rows")
    assert (
        submit.invoke(
            {
                "parent_role": "cost_of_revenue",
                "unit_multiplier": multiplier,
                "rows_json": json.dumps([{"label": "Products", "value": 45}]),
            }
        )
        == "Error: unit_multiplier must be a positive finite number."
    )
    assert not bundle.concepts[1]["dimensional_facts"]
    assert not out.get("recovered_breakdowns")


def test_breakdown_node_skips_llm_when_all_stored_and_xbrl_dims_present():
    stored_dims = [
        {
            "concept": "aapl:IPhoneMember",
            "label": "iPhone",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.001",
            "dimension_concept": True,
        },
        {
            "concept": "aapl:ServicesMember",
            "label": "Services",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.002",
            "dimension_concept": True,
        },
        {
            "concept": "aapl:ProductsMember",
            "label": "Products",
            "parent_concept": "us-gaap:CostOfRevenue",
            "path": "002.001.001",
            "dimension_concept": True,
        },
    ]
    repo = MagicMock()
    repo.collection.find.return_value = stored_dims
    norm_service = MagicMock()
    norm_service._get_concept_repo_by_form_type.return_value = repo

    bundle = _income_bundle(
        rev_dims=[
            {
                "value": 60_000_000.0,
                "dimension_details": {
                    "ProductOrServiceAxis": {"member_qname": "aapl:IPhoneMember"}
                },
            },
            {
                "value": 40_000_000.0,
                "dimension_details": {
                    "ProductOrServiceAxis": {"member_qname": "aapl:ServicesMember"}
                },
            },
        ],
        cost_dims=[
            {
                "value": -60_000_000.0,
                "dimension_details": {
                    "ProductOrServiceAxis": {"member_qname": "aapl:ProductsMember"}
                },
            },
        ],
    )
    llm = _StubBreakdownLLM([])
    node = make_revenue_cost_breakdown_node(norm_service, chat_llm=llm)
    node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "form_type": "10-Q",
            "html_text": "<html></html>",
            "bundles": [bundle],
        }
    )
    assert llm.step == 0


def test_breakdown_node_rejects_double_scaled_submission():
    """Pre-commit scale guard must reject already-scaled values paired with unit_multiplier > 1."""
    repo = MagicMock()
    repo.collection.find.return_value = []
    norm_service = MagicMock()
    norm_service._get_concept_repo_by_form_type.return_value = repo

    bundle = _income_bundle(rev_dims=[], cost_dims=[])
    html = """
    <html><body>
      <h2>Disaggregation of Revenue (in millions)</h2>
      <table><tr><th>Category</th><th>Q3 2026</th></tr>
        <tr><td>Products</td><td>60</td></tr>
        <tr><td>Services</td><td>40</td></tr>
      </table>
    </body></html>
    """
    llm = _StubBreakdownLLM(
        [
            # Attempt 1: double-scaled (60,000,000 * 1,000,000) -> MUST be rejected cleanly
            {
                "name": "submit_breakdown_rows",
                "args": {
                    "parent_role": "revenue",
                    "segment_type": "product_service",
                    "unit_multiplier": 1_000_000.0,
                    "rows_json": json.dumps(
                        [
                            {
                                "member": "custom:ProductsMember",
                                "label": "Products",
                                "value": 60_000_000,
                            },
                        ]
                    ),
                },
                "id": "bad_scale",
            },
            # Attempt 2: corrected unit_multiplier=1.0 -> MUST succeed
            {
                "name": "submit_breakdown_rows",
                "args": {
                    "parent_role": "revenue",
                    "segment_type": "product_service",
                    "unit_multiplier": 1.0,
                    "rows_json": json.dumps(
                        [
                            {
                                "member": "custom:ProductsMember",
                                "label": "Products",
                                "value": 60_000_000,
                            },
                            {
                                "member": "custom:ServicesMember",
                                "label": "Services",
                                "value": 40_000_000,
                            },
                        ]
                    ),
                },
                "id": "good_scale",
            },
        ]
    )

    node = make_revenue_cost_breakdown_node(norm_service, chat_llm=llm)
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "form_type": "10-Q",
            "html_text": html,
            "bundles": [bundle],
        }
    )

    assert len(out["recovered_breakdowns"]) == 2
    assert [r["value"] for r in out["recovered_breakdowns"]] == [
        60_000_000.0,
        40_000_000.0,
    ]


def test_filing_graph_contains_revenue_cost_breakdowns_node():
    dummy = MagicMock()
    graph = build_filing_graph(dummy)
    assert "revenue_cost_breakdowns" in set(graph.get_graph().nodes)


def test_breakdown_parent_role_may_be_the_line_items_tag():
    """PLTR: the model named the revenue line by its tag, the tool rejected
    it, and its step budget ran out before it retried; nothing was recovered."""
    stored = [
        {
            "concept": "aapl:ServicesMember",
            "label": "Services",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.002",
            "dimension_concept": True,
        },
        {
            "concept": "aapl:ProductsMember",
            "label": "Products",
            "parent_concept": "us-gaap:CostOfRevenue",
            "path": "002.001.001",
            "dimension_concept": True,
        },
    ]
    repo = MagicMock()
    repo.collection.find.return_value = stored
    norm_service = MagicMock()
    norm_service._get_concept_repo_by_form_type.return_value = repo
    bundle = _income_bundle(rev_dims=[], cost_dims=[])
    rev_tag = str(bundle.concepts[0]["concept"])
    cost_tag = str(bundle.concepts[1]["concept"])
    html = """
    <html><body>
      <h3>Disaggregation of Revenue</h3>
      <table><tr><td>Services</td><td>40</td></tr></table>
      <h3>Cost of Sales by Category</h3>
      <table><tr><td>Products</td><td>45</td></tr></table>
    </body></html>
    """

    def submit(tag, member, label, value, call_id):
        return {
            "name": "submit_breakdown_rows",
            "args": {
                "parent_role": tag,
                "segment_type": "product_service",
                "unit_multiplier": 1_000_000.0,
                "rows_json": json.dumps(
                    [{"member": member, "label": label, "value": value}]
                ),
            },
            "id": call_id,
        }

    llm = _StubBreakdownLLM(
        [
            submit(rev_tag, "aapl:ServicesMember", "Services", 40, "r1"),
            submit(cost_tag, "aapl:ProductsMember", "Products", 45, "r2"),
        ]
    )
    node = make_revenue_cost_breakdown_node(norm_service, chat_llm=llm)
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "form_type": "10-Q",
            "html_text": html,
            "bundles": [bundle],
        }
    )
    assert len(out["recovered_breakdowns"]) == 2
    assert bundle.concepts[0]["dimensional_facts"][0]["value"] == 40_000_000.0
    assert bundle.concepts[1]["dimensional_facts"][0]["value"] == 45_000_000.0


def test_a_lone_cost_of_revenue_row_is_not_a_breakdown_table():
    """PLTR's statements list one 'Cost of revenue' line; that started the
    agent on a filing with no cost breakdown and it ran out of steps."""
    from gotham.application.filings.agents.breakdowns.agent import (
        _find_candidate_html_tables,
    )

    lone = """<html><body><table>
      <tr><td></td><td>Three Months Ended</td></tr>
      <tr><td>Revenue</td><td>289,366</td></tr>
      <tr><td>Cost of revenue</td><td>94,385</td></tr>
      <tr><td>Gross profit</td><td>194,981</td></tr>
    </table></body></html>"""
    assert _find_candidate_html_tables(lone)[1] == []

    # MD&A section headings name the line, not a split.
    for heading in ("Cost of Revenue and Gross Profit", "Cost of revenue"):
        mdna = lone.replace("<table>", f"<h3>{heading}</h3><table>")
        assert _find_candidate_html_tables(mdna)[1] == [], heading
    titled = lone.replace("<table>", "<h3>Cost of Sales by Category</h3><table>")
    assert len(_find_candidate_html_tables(titled)[1]) == 1

    split = """<html><body><table>
      <tr><td></td><td>Three Months Ended</td></tr>
      <tr><td>Cost of sales:</td><td></td></tr>
      <tr><td>Products</td><td>45</td></tr>
      <tr><td>Services</td><td>15</td></tr>
      <tr><td>Total cost of sales</td><td>60</td></tr>
    </table></body></html>"""
    assert len(_find_candidate_html_tables(split)[1]) == 1


def test_breakdown_node_skips_llm_when_missing_stored_member_is_absent_from_html():
    """When XBRL already extracted >= 2 revenue breakdowns and a historically
    stored member (e.g. France) does not appear anywhere in the candidate
    revenue HTML tables, do not fire the breakdown LLM loop."""
    stored_dims = [
        {
            "concept": "country:US",
            "label": "United States",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.001",
            "dimension_concept": True,
        },
        {
            "concept": "country:GB",
            "label": "United Kingdom",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.002",
            "dimension_concept": True,
        },
        {
            "concept": "country:FR",
            "label": "France",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.003",
            "dimension_concept": True,
        },
    ]
    repo = MagicMock()
    repo.collection.find.return_value = stored_dims
    norm_service = MagicMock()
    norm_service._get_concept_repo_by_form_type.return_value = repo

    rev_dims = [
        {
            "value": 60_000_000.0,
            "dimensions": {"StatementGeographicalAxis": "US"},
            "dimension_details": {
                "StatementGeographicalAxis": {
                    "member_qname": "country:US",
                    "member_label": "United States",
                }
            },
        },
        {
            "value": 40_000_000.0,
            "dimensions": {"StatementGeographicalAxis": "GB"},
            "dimension_details": {
                "StatementGeographicalAxis": {
                    "member_qname": "country:GB",
                    "member_label": "United Kingdom",
                }
            },
        },
    ]
    bundle = _income_bundle(rev_dims=rev_dims, cost_dims=[])
    html = """<html><body>
      <h3>Disaggregation of Revenue by Geographic Region</h3>
      <table>
        <tr><td></td><td>Three Months Ended</td></tr>
        <tr><td>United States</td><td>60,000</td></tr>
        <tr><td>United Kingdom</td><td>40,000</td></tr>
        <tr><td>Total revenue</td><td>100,000</td></tr>
      </table>
    </body></html>"""

    class _NeverCalledLLM:
        def bind_tools(self, _tools):
            raise AssertionError(
                "breakdown LLM should not run when France is absent from HTML"
            )

    node = make_revenue_cost_breakdown_node(norm_service, chat_llm=_NeverCalledLLM())
    out = node(
        {
            "cik": "0001321655",
            "ticker": "PLTR",
            "form_type": "10-Q",
            "html_text": html,
            "bundles": [bundle],
        }
    )
    assert out["bundles"] == [bundle]


@pytest.mark.parametrize(
    ("concept", "label", "family"),
    [
        ("us-gaap:CostOfSalesMember", "Cost of revenue", None),
        ("x:CostOfSalesAsAPercentOfRevenueMember", "Cost of revenue", None),
        ("us-gaap:CostOfRevenueAbstract", "Cost of revenue:", None),
        ("us-gaap:CostOfRevenue", "Cost of revenue", "cost_of_revenue"),
        ("x:TotalCostOfSales", "Total", "cost_of_revenue"),
    ],
)
def test_a_member_is_never_a_cost_line(concept, label, family):
    """D-271: a member named after cost of sales was stored as an income line."""
    assert FlexibleXBRLExtractor._classify_rev_cost_family(concept, label) == family
