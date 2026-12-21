"""Unified, agent-owned hierarchy — encoder + graph wiring.

The model decides structure and equivalence; ``_materialize`` encodes parent /
position choices. Alias winners are checked against the latest reported period.
"""

from __future__ import annotations

from gotham.application.filings.pipeline import build_filing_graph
from gotham.application.filings.steps.hierarchy import _materialize, _stored_rows_for


def test_materialize_encodes_parent_position():
    rows, _ = _materialize(
        [
            {"concept": "us-gaap:Revenues", "parent": None, "position": 0},
            {
                "concept": "custom:ProductSegmentation",
                "parent": "us-gaap:Revenues",
                "position": 0,
                "abstract": True,
            },
            {
                "concept": "aapl:IPhoneMember",
                "parent": "custom:ProductSegmentation",
                "position": 0,
            },
            {"concept": "us-gaap:GrossProfit", "parent": None, "position": 1},
        ],
        [],
        {},
    )

    by = {r["concept"]: r for r in rows}
    assert by["us-gaap:Revenues"]["path"] == "001"
    assert by["custom:ProductSegmentation"]["path"] == "001.001"
    assert by["aapl:IPhoneMember"]["path"] == "001.001.001"
    assert by["us-gaap:GrossProfit"]["path"] == "002"


def test_legacy_dimensional_row_uses_concept_name_as_parent():
    parent_id = ObjectId()
    stale_parent_id = ObjectId()
    member = {
        "_id": ObjectId(),
        "concept": "country:US",
        "concept_name": "us-gaap:Revenue",
        "concept_id": stale_parent_id,
        "dimension_concept": True,
        "path": "001.001.001",
        "order_key": "b",
    }
    parent = {
        "_id": parent_id,
        "concept": "us-gaap:Revenue",
        "dimension_concept": False,
        "path": "001",
        "order_key": "a",
    }

    class _Collection:
        def find(self, query):
            return [member] if query.get("dimension_concept") is True else [parent]

    class _NormService:
        def _get_concept_repo_by_form_type(self, _form_type):
            return type("Repo", (), {"collection": _Collection()})()

    stored, _paths, _occupied, identity_paths, _orders = _stored_rows_for(
        _NormService(), _bundle([])
    )

    assert stored[1]["parent_concept"] == "us-gaap:Revenue"
    assert (
        identity_paths[("country:US", "us-gaap:Revenue", True, None)] == "001.001.001"
    )


def test_materialize_dims_under_grouping_header():
    rows, dims = _materialize(
        [
            {"concept": "us-gaap:Revenues", "parent": None, "position": 0},
            {
                "concept": "custom:ProductSegmentation",
                "parent": "us-gaap:Revenues",
                "position": 0,
                "abstract": True,
            },
        ],
        [
            {
                "concept": "aapl:IPhoneMember",
                "parent_header": "custom:ProductSegmentation",
                "parent_concept": "us-gaap:Revenues",
                "position": 0,
            },
        ],
        {},
    )
    assert dims[0]["path"].startswith("001.001.")


def test_materialize_respects_explicit_path():
    rows, _ = _materialize(
        [
            {"concept": "us-gaap:Revenues", "path": "001", "order_key": "a"},
            {"concept": "us-gaap:InterestPaidNet", "path": "555", "order_key": "a"},
        ],
        [],
        {},
    )
    by = {r["concept"]: r for r in rows}
    assert by["us-gaap:Revenues"]["path"] == "001"
    assert by["us-gaap:InterestPaidNet"]["path"] == "555"


def test_graph_has_only_the_unified_hierarchy_path():
    graph = build_filing_graph(_DummyService())
    nodes = set(graph.get_graph().nodes)
    assert "hierarchy_agent" in nodes
    # legacy nodes are gone
    assert "resolve_hierarchy" not in nodes
    assert "hierarchy_review" not in nodes
    assert "concept_resolve" not in nodes


class _DummyService:
    def normalize_statement_to_bundle(self, *a, **k):
        return None

    def persist_statement_bundle(self, *a, **k):
        return False

    def apply_hierarchy_updates(self, *a, **k):
        return None

    def update_hierarchy_seed_metadata(self, *a, **k):
        return None


import json
from datetime import datetime, timezone

from bson import ObjectId
from gotham.harness.models.messages import AIMessage

from gotham.domain.statements.models import StatementBundle
from gotham.application.filings.steps.hierarchy import make_hierarchy_agent_node


class _StubChat:
    """Emits decide_mapping + propose_hierarchy, then finalize."""

    def __init__(self, decide=None, rows=None, dims=None):
        self.decide = decide
        self.rows = rows or []
        self.dims = dims or []
        self.step = 0

    def bind_tools(self, tools):
        self.tools = tools
        return self

    def invoke(self, messages):
        self.step += 1
        if self.step == 1:
            calls = []
            if self.decide is not None:
                calls.append(
                    {
                        "name": "decide_mapping",
                        "args": {"concept_json": json.dumps(self.decide)},
                        "id": "m1",
                    }
                )
            calls.append(
                {
                    "name": "propose_hierarchy",
                    "args": {
                        "rows_json": json.dumps(self.rows),
                        "dims_json": json.dumps(self.dims),
                    },
                    "id": "p1",
                }
            )
            return AIMessage(content="", tool_calls=calls)
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "finalize_hierarchy",
                    "args": {
                        "result_json": json.dumps({"confirmed": True, "notes": "ok"})
                    },
                    "id": "f1",
                },
            ],
        )


class _Repo:
    def __init__(self, docs):
        self.collection = type(
            "C", (), {"find": lambda self, q=None, *a, **k: list(docs)}
        )()


class _Service:
    def __init__(self, stored, values=None):
        self._stored = stored
        self._values = values or []

    def _get_concept_repo_by_form_type(self, form_type):
        # only non-dim stored rows matter for the node's read
        return _Repo([s for s in self._stored if not s.get("dimension_concept")])

    def _get_value_repo_by_form_type(self, form_type):
        return _Repo(self._values)


def _bundle(concepts, dims=None):
    return StatementBundle(
        company_cik="0000320193",
        statement_type="income",
        form_type="10-Q",
        reporting_period={"fiscal_year": 2026, "quarter": 3},
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=concepts,
        abstract_concepts=[],
        dimensional_concepts=dims or [],
    )


def test_unified_node_materializes_and_attaches_merge():
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        }
    ]
    bundle = _bundle(
        [
            {
                "concept": "us-gaap:SalesRevenueNet",
                "label": "Net sales",
                "value": 100.0,
            },
            {"concept": "us-gaap:CostOfRevenue", "label": "Cost", "value": 40.0},
        ]
    )
    node = make_hierarchy_agent_node(
        _Service(stored),
        chat_llm=_StubChat(
            decide={
                "concept": "us-gaap:SalesRevenueNet",
                "same_as": "us-gaap:Revenues",
                "keep_tag": "stored",
            },
            rows=[
                {"concept": "us-gaap:SalesRevenueNet", "parent": None, "position": 0},
                {"concept": "us-gaap:CostOfRevenue", "parent": None, "position": 1},
            ],
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    by = {c["concept"]: c for c in bundle.concepts}
    assert by["us-gaap:SalesRevenueNet"]["path"] == "001"
    assert by["us-gaap:CostOfRevenue"]["path"] == "002"
    assert by["us-gaap:SalesRevenueNet"].get("_concept_target") == "us-gaap:Revenues"


def test_unified_node_records_newest_tag_promotion():
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        }
    ]
    bundle = _bundle(
        [
            {
                "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                "label": "Revenue",
                "value": 100.0,
            },
        ]
    )
    service = _Service(
        stored,
        values=[
            {
                "concept_id": stored[0]["_id"],
                "cik": "0000320193",
                "dimension_value": False,
                "reporting_period": {
                    "period_date": "2025-09-30",
                    "fiscal_year": 2025,
                    "quarter": 3,
                },
            }
        ],
    )
    node = make_hierarchy_agent_node(
        service,
        chat_llm=_StubChat(
            decide={
                "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                "same_as": "us-gaap:Revenues",
                "keep_tag": "stored",
            },
            rows=[
                {
                    "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                    "parent": None,
                    "position": 0,
                }
            ],
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    promos = out.get("concept_promotions") or []
    assert len(promos) == 1
    assert promos[0]["from_concept"] == "us-gaap:Revenues"
    assert (
        promos[0]["to_concept"]
        == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    )


def test_unified_node_keeps_stored_tag_when_incoming_period_is_older():
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        }
    ]
    incoming = "us-gaap:OldRevenueAlias"
    bundle = _bundle([{"concept": incoming, "label": "Revenue", "value": 100.0}])
    service = _Service(
        stored,
        values=[
            {
                "concept_id": stored[0]["_id"],
                "cik": "0000320193",
                "dimension_value": False,
                "reporting_period": {
                    "period_date": "2027-09-30",
                    "fiscal_year": 2027,
                    "quarter": 3,
                },
            }
        ],
    )
    node = make_hierarchy_agent_node(
        service,
        chat_llm=_StubChat(
            decide={
                "concept": incoming,
                "same_as": "us-gaap:Revenues",
                "keep_tag": "incoming",
            },
            rows=[{"concept": incoming, "parent": None, "position": 0}],
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out.get("concept_promotions") == []
    assert bundle.concepts[0].get("_concept_target") == "us-gaap:Revenues"
    assert bundle.concepts[0]["path"] == "001"


def test_materialize_preserves_order_field_over_alphabetical():
    # Z-concept comes first in reading order (order 1); A-concept comes second (order 2)
    # Alphabetical sorting would put A at 001 and Z at 002.
    rows, _ = _materialize(
        [
            {"concept": "us-gaap:ZRevenues", "parent": None, "order": 1},
            {"concept": "us-gaap:ACostOfRevenue", "parent": None, "order": 2},
        ],
        [],
        {},
    )
    by = {r["concept"]: r for r in rows}
    assert by["us-gaap:ZRevenues"]["path"] == "001"
    assert by["us-gaap:ACostOfRevenue"]["path"] == "002"


def test_materialize_promotes_custom_headers_from_dims():
    rows, dims = _materialize(
        [{"concept": "us-gaap:Revenues", "parent": None, "order": 1}],
        [
            {
                "member": "custom:ProductSegmentation",
                "parent": "us-gaap:Revenues",
                "abstract": True,
                "order": 1,
            },
            {
                "member": "aapl:IPhoneMember",
                "parent": "custom:ProductSegmentation",
                "order": 1,
            },
        ],
        {},
    )
    row_by = {r["concept"]: r for r in rows}
    assert "custom:ProductSegmentation" in row_by
    assert row_by["custom:ProductSegmentation"]["path"] == "001.001"
    assert len(dims) == 1
    assert dims[0]["concept"] == "aapl:IPhoneMember"
    assert dims[0]["path"] == "001.001.001"


def test_materialize_keeps_same_header_under_each_parent():
    """Regression: a grouping header (custom:ProductSegmentation) must exist
    once PER PARENT.  Name-only identity used to collapse the two into one row
    and orphan every parent but the last writer."""
    rows, dims = _materialize(
        [
            {"concept": "us-gaap:Revenues", "parent": None, "order": 1},
            {
                "concept": "us-gaap:CostOfGoodsAndServicesSold",
                "parent": None,
                "order": 2,
            },
        ],
        [
            {
                "concept": "custom:ProductSegmentation",
                "parent": "us-gaap:Revenues",
                "abstract": True,
                "order": 1,
            },
            {
                "concept": "aapl:IPhoneMember",
                "parent_concept": "us-gaap:Revenues",
                "parent_header": "custom:ProductSegmentation",
                "order": 1,
            },
            {
                "concept": "custom:ProductSegmentation",
                "parent": "us-gaap:CostOfGoodsAndServicesSold",
                "abstract": True,
                "order": 1,
            },
            {
                "concept": "us-gaap:ProductMember",
                "parent_concept": "us-gaap:CostOfGoodsAndServicesSold",
                "parent_header": "custom:ProductSegmentation",
                "order": 1,
            },
        ],
        {},
    )
    headers = [r for r in rows if r["concept"] == "custom:ProductSegmentation"]
    assert len(headers) == 2, "same header under two parents must not collapse"
    assert {h["path"] for h in headers} == {"001.001", "002.001"}
    by_concept = {d["concept"]: d for d in dims}
    assert by_concept["aapl:IPhoneMember"]["path"].startswith("001.001.")
    assert by_concept["us-gaap:ProductMember"]["path"].startswith("002.001.")


def test_materialize_rescopes_mismatched_parent_header_to_actual_parent():
    """If a dim under OperatingIncomeLoss accidentally references custom:RevenueSegmentSegmentation
    owned by Revenues, _materialize must re-scope it to OperatingIncomeSegmentSegmentation."""
    rows, dims = _materialize(
        [
            {
                "concept": "us-gaap:Revenues",
                "label": "Net Sales",
                "parent": None,
                "order": 1,
            },
            {
                "concept": "custom:RevenueSegmentSegmentation",
                "label": "Net Sales Segment Segmentation",
                "parent": "us-gaap:Revenues",
                "abstract": True,
                "order": 1,
            },
            {
                "concept": "us-gaap:OperatingIncomeLoss",
                "label": "Operating Income",
                "parent": None,
                "order": 2,
            },
        ],
        [
            {
                "concept": "hrl:RetailSegmentMember",
                "parent_concept": "us-gaap:Revenues",
                "parent_header": "custom:RevenueSegmentSegmentation",
                "order": 1,
            },
            {
                "concept": "hrl:RetailSegmentMember",
                "parent_concept": "us-gaap:OperatingIncomeLoss",
                "parent_header": "custom:RevenueSegmentSegmentation",
                "order": 1,
            },
        ],
        {},
    )
    op_dims = [d for d in dims if d["parent_concept"] == "us-gaap:OperatingIncomeLoss"]
    assert len(op_dims) == 1
    assert op_dims[0]["parent_header"] == "custom:OperatingIncomeSegmentSegmentation"
    assert op_dims[0]["path"].startswith("002.001.")


def test_materialize_never_reuses_a_stored_path_held_by_an_absent_row():
    """Regression: a newly-added row must not steal the slot of an existing
    row the agent did not re-propose (that is how duplicate paths appear)."""
    rows, _ = _materialize(
        [
            {"concept": "us-gaap:Revenues", "parent": None, "order": 1},
            {"concept": "us-gaap:GrossProfit", "parent": None, "order": 2},
        ],
        [],
        {"us-gaap:Revenues": "001"},
        occupied_paths={"001", "002"},
    )
    by = {r["concept"]: r for r in rows}
    assert by["us-gaap:Revenues"]["path"] == "001"  # keeps its stored slot
    assert by["us-gaap:GrossProfit"]["path"] == "003"  # cannot take 002


def test_query_hierarchy_diff_and_header_consistency_lint():
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    stored = [
        {
            "concept": "us-gaap:Revenues",
            "path": "001",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "concept": "custom:ProductSegmentation",
            "path": "001.001",
            "parent_concept": "us-gaap:Revenues",
            "abstract": True,
            "dimension_concept": False,
        },
        {
            "concept": "aapl:IPhoneMember",
            "path": "001.001.001",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": True,
        },
    ]
    filing = [
        {"concept": "us-gaap:Revenues", "dimension_concept": False},
        {"concept": "aapl:IPhoneMember", "dimension_concept": True},
        {
            "concept": "us-gaap:CostOfRevenue",
            "dimension_concept": False,
        },  # new line item
    ]
    proposal = {}
    tools = build_unified_hierarchy_tools(stored, filing, proposal)
    tools_by_name = {t.name: t for t in tools}

    diff_output = proposal.get("_context_dump", "")
    assert "MATCHED" in diff_output
    assert "us-gaap:Revenues" in diff_output
    assert "NEW INCOMING CONCEPTS" in diff_output
    assert "us-gaap:CostOfRevenue" in diff_output
    assert "EXISTING STORED GROUPING HEADERS" in diff_output
    assert "custom:ProductSegmentation" in diff_output

    # Test inline linter inside propose_hierarchy catches duplicate header spelling
    lint_report = tools_by_name["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {"concept": "us-gaap:Revenues", "parent": None, "order": 1},
                    {
                        "concept": "custom:ProductSegment",
                        "parent": "us-gaap:Revenues",
                        "order": 1,
                    },  # typo/inconsistent header
                ]
            ),
            "dims_json": "[]",
        }
    )
    assert "Reuse existing header" in lint_report


def test_propose_hierarchy_incremental_additions_merge():
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    stored = [
        {
            "concept": "us-gaap:Revenues",
            "path": "001",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "concept": "us-gaap:CostOfRevenue",
            "path": "002",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "concept": "aapl:IPhoneMember",
            "path": "001.001",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": True,
        },
    ]
    filing = [
        {"concept": "us-gaap:Revenues", "dimension_concept": False},
        {"concept": "us-gaap:CostOfRevenue", "dimension_concept": False},
        {"concept": "us-gaap:GrossProfit", "dimension_concept": False},  # new line item
        {"concept": "aapl:IPhoneMember", "dimension_concept": True},
        {"concept": "aapl:MacMember", "dimension_concept": True},  # new dim
    ]
    proposal = {}
    tools = build_unified_hierarchy_tools(stored, filing, proposal)
    tools_by_name = {t.name: t for t in tools}

    # Pre-computed context lives in proposal["_context_dump"]; only action tools
    # are exposed to the LLM so it never burns turns on redundant reads/lints.
    assert set(tools_by_name) == {
        "decide_mapping",
        "propose_hierarchy",
        "move_row",
        "remove_row",
        "exit_loop",
    }
    assert "_context_dump" in proposal

    # Agent passes ONLY the NEW items in propose_hierarchy (partial merge);
    # stored rows are merged back with explicit positional ranks.
    res = tools_by_name["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {"concept": "us-gaap:GrossProfit", "parent": None, "order": 3},
                ]
            ),
            "dims_json": json.dumps(
                [
                    {
                        "concept": "aapl:MacMember",
                        "parent_concept": "us-gaap:Revenues",
                        "order": 2,
                    },
                ]
            ),
        }
    )

    assert "OK" in res
    # propose accumulates only what the agent passed (stored merge happens at
    # preview time), and later revisions never erase earlier rows.
    row_concepts = [r["concept"] for r in proposal["rows"]]
    assert row_concepts == ["us-gaap:GrossProfit"]
    dim_concepts = [d["concept"] for d in proposal["dims"]]
    assert dim_concepts == ["aapl:MacMember"]

    # A second (revision) call must NOT erase the first call's rows.
    tools_by_name["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {"concept": "us-gaap:CostOfRevenue", "parent": None, "order": 2},
                ]
            ),
            "dims_json": "[]",
        }
    )
    row_concepts = [r["concept"] for r in proposal["rows"]]
    assert "us-gaap:GrossProfit" in row_concepts
    assert "us-gaap:CostOfRevenue" in row_concepts
    assert len(proposal["rows"]) == 2

    dim_concepts = [d["concept"] for d in proposal["dims"]]
    assert "aapl:IPhoneMember" not in dim_concepts
    assert "aapl:MacMember" in dim_concepts
    assert len(proposal["dims"]) == 1


def _stored_context(docs):
    """Mirror _stored_rows_for's sorted read + identity maps for a unit test."""
    main = [d for d in docs if not d.get("dimension_concept")]
    main.sort(
        key=lambda s: (
            str(s.get("parent_concept") or ""),
            str(s.get("order_key") or ""),
            str(s.get("path") or ""),
        )
    )
    path_by_concept = {}
    for s in main:
        if s.get("concept") and s.get("path"):
            path_by_concept.setdefault(s["concept"], str(s["path"]))
    occupied = {
        str(s["path"]) for s in main if s.get("path") and str(s["path"]) != "555"
    }
    identity_paths, identity_order_keys = {}, {}
    for s in main:
        if not s.get("concept") or not s.get("path"):
            continue
        key = (s["concept"], s.get("parent_concept"), False, s.get("parent_header"))
        identity_paths.setdefault(key, str(s["path"]))
        if s.get("order_key") is not None:
            identity_order_keys.setdefault(key, str(s["order_key"]))
    return main, path_by_concept, occupied, identity_paths, identity_order_keys


def test_incremental_merge_preserves_stored_order_keys_no_drift():
    """Regression: a new concept must never reshuffle existing siblings' order_keys.

    This is the corruption the agent-owned hierarchy used to produce — existing
    rows were re-keyed from Mongo's arbitrary find() order on the next filing.
    """
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    # Filing 1: seed three siblings under Revenues.
    seed = [
        {"concept": "us-gaap:Revenues", "parent": None, "order": 1},
        {"concept": "us-gaap:ProductMember", "parent": "us-gaap:Revenues", "order": 1},
        {"concept": "us-gaap:ServiceMember", "parent": "us-gaap:Revenues", "order": 2},
        {"concept": "us-gaap:HardwareMember", "parent": "us-gaap:Revenues", "order": 3},
    ]
    rows1, _ = _materialize(seed, [], {})
    docs = [
        {
            "concept": r["concept"],
            "path": r["path"],
            "order_key": r["order_key"],
            "parent_concept": r.get("parent"),
            "dimension_concept": False,
        }
        for r in rows1
    ]

    # Filing 2: partial merge adding a new sibling (stored rows have no explicit
    # position, so they must keep their stored order_keys).
    stored, sp, occ, idp, idok = _stored_context(docs)
    filing = [{"concept": d["concept"]} for d in docs] + [
        {"concept": "us-gaap:CloudMember"}
    ]
    proposal = {"merges": {}, "rows": [], "dims": []}
    tools = build_unified_hierarchy_tools(
        stored,
        filing,
        proposal,
        stored_paths=sp,
        occupied_paths=occ,
        identity_paths=idp,
        identity_order_keys=idok,
        materialize=_materialize,
    )
    tb = {t.name: t for t in tools}
    assert "propose_hierarchy" in tb
    assert "_context_dump" in proposal

    res = tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {
                        "concept": "us-gaap:CloudMember",
                        "parent": "us-gaap:Revenues",
                        "order": 4,
                    },
                ]
            ),
            "dims_json": "[]",
        }
    )
    assert "Structural check clean" in res

    rows = proposal["_preview"]["rows"]
    by = {r["concept"]: r for r in rows}
    # Existing siblings keep their stored order_keys (a, b, c) — no drift.
    for d in docs:
        if d["concept"] == "us-gaap:Revenues":
            continue
        assert by[d["concept"]]["order_key"] == d["order_key"], d["concept"]
        assert by[d["concept"]]["path"] == d["path"], d["concept"]
    # New sibling is appended (next free path slot) after the existing three.
    assert by["us-gaap:CloudMember"]["path"] == "001.004"


class _NoPreviewChat:
    """Single-pass prediction: calls propose_hierarchy once and finalizes without preview_hierarchy."""

    def __init__(self):
        self.step = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.step += 1
        if self.step == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "propose_hierarchy",
                        "args": {
                            "rows_json": json.dumps(
                                [
                                    {
                                        "concept": "us-gaap:Revenues",
                                        "parent": None,
                                        "position": 0,
                                    },
                                ]
                            ),
                            "dims_json": "[]",
                        },
                        "id": "p1",
                    },
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "finalize_hierarchy",
                    "args": {"result_json": json.dumps({"status": "done"})},
                    "id": "f1",
                },
            ],
        )


class _NoProposalChat:
    """Finalizes without ever proposing a hierarchy."""

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "finalize_hierarchy",
                    "args": {"result_json": json.dumps({"status": "done"})},
                    "id": "f1",
                },
            ],
        )


def test_node_materializes_on_single_pass_without_preview():
    """Single-pass prediction: propose_hierarchy() materializes immediately without requiring preview_hierarchy()."""
    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenue", "value": 100.0},
        ]
    )
    node = make_hierarchy_agent_node(_Service([]), chat_llm=_NoPreviewChat())
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    assert bundle.concepts[0].get("_hierarchy_resolved") is True
    assert bundle.concepts[0].get("path") == "001"
    assert bundle.concepts[0].get("order_key") == "a"


def test_node_skips_bundle_when_agent_never_proposes():
    """If the agent never proposes any hierarchy rows at all, nothing is written."""
    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenue", "value": 100.0},
        ]
    )
    node = make_hierarchy_agent_node(_Service([]), chat_llm=_NoProposalChat())
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    assert not bundle.concepts[0].get("_hierarchy_resolved")
    assert not bundle.concepts[0].get("path")


def test_agentic_critic_and_move_remove_tools():
    """The agent gets a critic (check_hierarchy) + actions (move_row/remove_row):
    it detects a spurious wrapper root and a missing parent, then fixes both."""
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    proposal = {"merges": {}, "rows": [], "dims": []}
    filing = [
        {"concept": c}
        for c in [
            "us-gaap:NetCashProvidedByUsedInOperatingActivities",
            "us-gaap:NetIncomeLoss",
            "us-gaap:DepreciationDepletionAndAmortization",
        ]
    ]
    tools = build_unified_hierarchy_tools(
        [],
        filing,
        proposal,
        statement_type="cashflow",
        stored_paths={},
        occupied_paths=set(),
        identity_paths={},
        identity_order_keys={},
        materialize=_materialize,
    )
    tb = {t.name: t for t in tools}
    assert {"propose_hierarchy", "move_row", "remove_row"} <= set(tb)

    # Agent proposes a spurious whole-statement wrapper ROOT and a missing parent;
    # propose_hierarchy runs the inline structural critic automatically.
    report = tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {
                        "concept": "custom:OperatingActivitiesSection",
                        "parent": None,
                        "order": 1,
                        "abstract": True,
                    },
                    {
                        "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                        "parent": "custom:OperatingActivitiesSection",
                        "order": 1,
                    },
                    {
                        "concept": "us-gaap:DepreciationDepletionAndAmortization",
                        "parent": "us-gaap:GhostParent",
                        "order": 2,
                    },
                ]
            ),
            "dims_json": "[]",
        }
    )
    assert "whole-statement wrapper" in report
    assert "GhostParent" in report

    # Agent fixes: remove the wrapper, move the rows to real placements.
    tb["remove_row"].invoke(
        {"row_json": json.dumps({"concept": "custom:OperatingActivitiesSection"})}
    )
    tb["move_row"].invoke(
        {
            "row_json": json.dumps(
                {
                    "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                    "parent": None,
                    "position": 1,
                }
            )
        }
    )
    report2 = tb["move_row"].invoke(
        {
            "row_json": json.dumps(
                {
                    "concept": "us-gaap:DepreciationDepletionAndAmortization",
                    "parent": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                    "position": 2,
                }
            )
        }
    )
    assert "whole-statement wrapper" not in report2
    assert "GhostParent" not in report2


def test_reproposal_does_not_resurrect_a_removed_row():
    """Once the agent removes a row, a later propose_hierarchy() that still
    lists it (e.g. copied from the bundle) must NOT add it back — otherwise the
    agent thrashes remove→propose→remove. Re-adding is done via move_row."""
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    proposal = {"merges": {}, "rows": [], "dims": []}
    filing = [
        {"concept": c}
        for c in [
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "custom:GeographicSegmentation",
        ]
    ]
    tools = build_unified_hierarchy_tools(
        [],
        filing,
        proposal,
        statement_type="income",
        stored_paths={},
        occupied_paths=set(),
        identity_paths={},
        identity_order_keys={},
        materialize=_materialize,
    )
    tb = {t.name: t for t in tools}

    tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {
                        "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                        "parent": None,
                        "order": 1,
                        "abstract": True,
                    },
                    {
                        "concept": "custom:GeographicSegmentation",
                        "parent": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                        "order": 1,
                    },
                ]
            ),
            "dims_json": "[]",
        }
    )
    tb["remove_row"].invoke(
        {"row_json": json.dumps({"concept": "custom:GeographicSegmentation"})}
    )

    # A revision that still carries the removed row (the bundle's full list).
    tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {
                        "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                        "parent": None,
                        "order": 1,
                        "abstract": True,
                    },
                    {
                        "concept": "custom:GeographicSegmentation",
                        "parent": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                        "order": 1,
                    },
                ]
            ),
            "dims_json": "[]",
        }
    )
    assert "custom:GeographicSegmentation" not in {
        r.get("concept") for r in proposal["rows"]
    }

    # …but an explicit move_row() re-adds it deliberately.
    tb["move_row"].invoke(
        {
            "row_json": json.dumps(
                {
                    "concept": "custom:GeographicSegmentation",
                    "parent": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                    "position": 1,
                }
            )
        }
    )
    assert "custom:GeographicSegmentation" in {
        r.get("concept") for r in proposal["rows"]
    }


def test_incremental_new_dims_route_to_agent_with_html_tools(monkeypatch):
    """When new dimensional members appear, hierarchy_agent_node routes them to the
    ADK Hierarchy Agent with HTML table inspection tools available."""
    from gotham.application.filings.steps import hierarchy as hierarchy_agent

    seen_tools = []

    def _fake_loop(system, task, tools, **kwargs):
        seen_tools.extend(t.name for t in tools)
        return {"status": "done"}

    monkeypatch.setattr(hierarchy_agent, "run_agent_loop", _fake_loop)

    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        },
    ]
    bundle = _bundle(
        concepts=[{"concept": "us-gaap:Revenues", "label": "Revenues", "value": 100.0}],
        dims=[
            {
                "concept": "country:US",
                "label": "United States",
                "parent_concept": "us-gaap:Revenues",
                "segment_type": "geographic",
            },
        ],
    )
    node = make_hierarchy_agent_node(_Service(stored))
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    assert "find_html_table_by_value" in seen_tools
    assert "list_html_tables" in seen_tools
    assert "read_html_table" in seen_tools
    assert "search_html_text" not in seen_tools


def test_programmatic_incremental_fast_path_hands_over_to_llm_on_alias_candidate(
    monkeypatch,
):
    """When a new line item shares semantic tokens with an absent stored concept,
    programmatic fast-path yields to the LLM agent for alias/mapping resolution."""
    from gotham.application.filings.steps import hierarchy as hierarchy_agent

    called = []

    def _fake_loop(*_a, **_k):
        called.append(1)
        return {}

    monkeypatch.setattr(hierarchy_agent, "run_agent_loop", _fake_loop)

    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:OperatingExpenses",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
            "abstract": True,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:ResearchAndDevelopmentExpense",
            "path": "001.001",
            "order_key": "a",
            "parent_concept": "us-gaap:OperatingExpenses",
            "dimension_concept": False,
        },
    ]
    # ResearchAndDevelopmentExpense is absent from the filing, replaced by a likely alias under the same parent
    bundle = _bundle(
        [
            {
                "concept": "us-gaap:OperatingExpenses",
                "label": "Operating expenses",
                "path": "001",
                "abstract": True,
            },
            {
                "concept": "us-gaap:ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
                "label": "Research and development",
                "path": "001.001",
                "value": 50.0,
            },
        ]
    )
    node = make_hierarchy_agent_node(_Service(stored))
    node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert called == [1]  # handed over to LLM agent!


def test_existing_hierarchy_never_changed_and_new_child_gets_incremental_order_key():
    """Verify user rule:
    1. If a stock already exists in DB, NEVER make changes to existing hierarchy.
    2. If a new concept is found that does not exist in our existing hierarchy, only insert that concept.
    3. If that new concept is a child of any concept, insert with incremental path and incremental order key.
    4. Sibling children on various paths (e.g. 001.00100 and 001.002 with order keys a, b, c) are untouched.
    """
    # Existing DB hierarchy for Revenue and its 3 children
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:ProductRevenueNet",
            "path": "001.00100",
            "order_key": "a",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:ServiceRevenueNet",
            "path": "001.002",
            "order_key": "b",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "custom:CloudRevenue",
            "path": "001.003",
            "order_key": "c",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": False,
        },
    ]

    # Incoming filing has the 4 existing concepts PLUS 2 new child concepts under Revenues
    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenues", "value": 1000.0},
            {
                "concept": "us-gaap:ProductRevenueNet",
                "label": "Product",
                "parent_concept": "us-gaap:Revenues",
                "value": 500.0,
            },
            {
                "concept": "us-gaap:ServiceRevenueNet",
                "label": "Service",
                "parent_concept": "us-gaap:Revenues",
                "value": 300.0,
            },
            {
                "concept": "custom:CloudRevenue",
                "label": "Cloud",
                "parent_concept": "us-gaap:Revenues",
                "value": 100.0,
            },
            {
                "concept": "custom:NewHardwareChild",
                "label": "New Hardware",
                "parent_concept": "us-gaap:Revenues",
                "value": 50.0,
            },
            {
                "concept": "custom:NewAiChild",
                "label": "New AI",
                "parent_concept": "us-gaap:Revenues",
                "value": 50.0,
            },
        ]
    )

    service = _Service(stored)
    node = make_hierarchy_agent_node(
        service,
        chat_llm=_StubChat(
            rows=[
                {"concept": c, "parent": "us-gaap:Revenues", "position": p}
                for p, c in ((3, "custom:NewHardwareChild"), (4, "custom:NewAiChild"))
            ]
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    plan = out.get("hierarchy_plan") or {}
    # Rule 1: existing_updates must be strictly empty so DB is never modified
    assert plan.get("existing_updates") == []

    by = {c["concept"]: c for c in bundle.concepts}
    # Existing concepts MUST keep their exact stored paths and order keys
    assert by["us-gaap:Revenues"]["path"] == "001"
    assert by["us-gaap:Revenues"]["order_key"] == "a"
    assert by["us-gaap:ProductRevenueNet"]["path"] == "001.00100"
    assert by["us-gaap:ProductRevenueNet"]["order_key"] == "a"
    assert by["us-gaap:ServiceRevenueNet"]["path"] == "001.002"
    assert by["us-gaap:ServiceRevenueNet"]["order_key"] == "b"
    assert by["custom:CloudRevenue"]["path"] == "001.003"
    assert by["custom:CloudRevenue"]["order_key"] == "c"

    # New concepts receive incremental paths (avoiding 001.00100 collision) and incremental order keys
    assert by["custom:NewHardwareChild"]["path"] == "001.101"
    assert by["custom:NewHardwareChild"]["order_key"] == "d"
    assert by["custom:NewHardwareChild"]["parent_concept"] == "us-gaap:Revenues"

    assert by["custom:NewAiChild"]["path"] == "001.102"
    assert by["custom:NewAiChild"]["order_key"] == "e"
    assert by["custom:NewAiChild"]["parent_concept"] == "us-gaap:Revenues"


def test_existing_hierarchy_never_changed_and_new_parent_gets_incremental_order_key():
    """Verify that when a new root / new parent concept arrives:
    1. All existing stored roots keep their stored paths and order keys untouched.
    2. The new parent concept receives the next incremental root path and incremental order key.
    3. New children under that new parent receive incremental child paths and order keys under it.
    """
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:CostOfRevenue",
            "path": "002",
            "order_key": "b",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:GrossProfit",
            "path": "003",
            "order_key": "c",
            "parent_concept": None,
            "dimension_concept": False,
        },
    ]

    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenues", "value": 1000.0},
            {
                "concept": "us-gaap:CostOfRevenue",
                "label": "Cost of Revenue",
                "value": 600.0,
            },
            {"concept": "us-gaap:GrossProfit", "label": "Gross Profit", "value": 400.0},
            {
                "concept": "us-gaap:OperatingExpenses",
                "label": "Operating Expenses",
                "parent_concept": None,
                "value": 200.0,
            },
            {
                "concept": "us-gaap:ResearchAndDevelopmentExpense",
                "label": "R&D",
                "parent_concept": "us-gaap:OperatingExpenses",
                "value": 120.0,
            },
        ]
    )

    service = _Service(stored)
    node = make_hierarchy_agent_node(
        service,
        chat_llm=_StubChat(
            rows=[
                {"concept": "us-gaap:OperatingExpenses", "parent": None, "position": 3},
                {
                    "concept": "us-gaap:ResearchAndDevelopmentExpense",
                    "parent": "us-gaap:OperatingExpenses",
                    "position": 0,
                },
            ]
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    plan = out.get("hierarchy_plan") or {}
    assert plan.get("existing_updates") == []

    by = {c["concept"]: c for c in bundle.concepts}
    # Existing stored roots are untouched:
    assert by["us-gaap:Revenues"]["path"] == "001"
    assert by["us-gaap:Revenues"]["order_key"] == "a"
    assert by["us-gaap:CostOfRevenue"]["path"] == "002"
    assert by["us-gaap:CostOfRevenue"]["order_key"] == "b"
    assert by["us-gaap:GrossProfit"]["path"] == "003"
    assert by["us-gaap:GrossProfit"]["order_key"] == "c"

    # New parent concept gets incremental root path (004) and incremental order key (d):
    assert by["us-gaap:OperatingExpenses"]["path"] == "004"
    assert by["us-gaap:OperatingExpenses"]["order_key"] == "d"
    assert by["us-gaap:OperatingExpenses"]["parent_concept"] is None

    # New child under the new parent gets incremental path (004.001) and order key (a):
    assert by["us-gaap:ResearchAndDevelopmentExpense"]["path"] == "004.001"
    assert by["us-gaap:ResearchAndDevelopmentExpense"]["order_key"] == "a"
    assert (
        by["us-gaap:ResearchAndDevelopmentExpense"]["parent_concept"]
        == "us-gaap:OperatingExpenses"
    )


def test_new_root_between_existing_roots_uses_fractional_lexicographic_order_key():
    """Verify that when a new root is positioned between existing roots (e.g. between 'a' and 'b'):
    1. Stored roots keep their exact paths and order keys ('a', 'b', 'c').
    2. New root gets next incremental path (e.g. '004') and fractional order key ('an' between 'a' and 'b').
    3. New child concept under an existing parent keeps using next incremental order key ('d').
    """
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:CostOfRevenue",
            "path": "002",
            "order_key": "b",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:GrossProfit",
            "path": "003",
            "order_key": "c",
            "parent_concept": None,
            "dimension_concept": False,
        },
        # Existing children under Revenues
        {
            "_id": ObjectId(),
            "concept": "us-gaap:ProductRevenueNet",
            "path": "001.001",
            "order_key": "a",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "us-gaap:ServiceRevenueNet",
            "path": "001.002",
            "order_key": "b",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "custom:CloudRevenue",
            "path": "001.003",
            "order_key": "c",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": False,
        },
    ]

    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenues", "value": 1000.0},
            {
                "concept": "us-gaap:CostOfRevenue",
                "label": "Cost of Revenue",
                "value": 600.0,
            },
            {"concept": "us-gaap:GrossProfit", "label": "Gross Profit", "value": 400.0},
            # New root positioned between Revenues (pos 0) and CostOfRevenue (pos 1):
            {
                "concept": "custom:ExciseTaxes",
                "label": "Excise Taxes",
                "parent_concept": None,
                "value": 50.0,
            },
            # New child under Revenues:
            {
                "concept": "custom:NewHardwareRevenue",
                "label": "Hardware",
                "parent_concept": "us-gaap:Revenues",
                "value": 200.0,
            },
        ]
    )

    service = _Service(stored)
    node = make_hierarchy_agent_node(
        service,
        chat_llm=_StubChat(
            rows=[
                # Position 1 puts it between Revenues (0) and CostOfRevenue (1)
                {"concept": "custom:ExciseTaxes", "parent": None, "position": 1},
                {
                    "concept": "custom:NewHardwareRevenue",
                    "parent": "us-gaap:Revenues",
                    "position": 3,
                },
            ]
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    plan = out.get("hierarchy_plan") or {}
    assert plan.get("existing_updates") == []

    by = {c["concept"]: c for c in bundle.concepts}
    # 1. Stored roots and children are 100% frozen
    assert by["us-gaap:Revenues"]["path"] == "001"
    assert by["us-gaap:Revenues"]["order_key"] == "a"
    assert by["us-gaap:CostOfRevenue"]["path"] == "002"
    assert by["us-gaap:CostOfRevenue"]["order_key"] == "b"
    assert by["us-gaap:GrossProfit"]["path"] == "003"
    assert by["us-gaap:GrossProfit"]["order_key"] == "c"

    # 2. New root between Revenues ('a') and CostOfRevenue ('b') gets fractional order key 'an'
    assert by["custom:ExciseTaxes"]["path"] == "004"
    assert by["custom:ExciseTaxes"]["order_key"] == "an"
    assert "a" < by["custom:ExciseTaxes"]["order_key"] < "b"

    # 3. New child under Revenues gets next incremental order key 'd' (after a, b, c)
    assert by["custom:NewHardwareRevenue"]["path"] == "001.004"
    assert by["custom:NewHardwareRevenue"]["order_key"] == "d"


class _MappingOnlyStubChat:
    """Stub LLM for --no-new-concept: calls decide_mapping then finalize_hierarchy."""

    def __init__(self, decisions=None):
        self.decisions = list(decisions or [])
        self.step = 0
        self.tools = []

    def bind_tools(self, tools):
        self.tools = tools
        return self

    def invoke(self, messages):
        self.step += 1
        if self.step == 1 and self.decisions:
            calls = [
                {
                    "name": "decide_mapping",
                    "args": {"concept_json": json.dumps(d)},
                    "id": f"m{i}",
                }
                for i, d in enumerate(self.decisions)
            ]
            return AIMessage(content="", tool_calls=calls)
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "finalize_hierarchy",
                    "args": {
                        "result_json": json.dumps(
                            {"confirmed": True, "notes": "mapped"}
                        )
                    },
                    "id": "f1",
                },
            ],
        )


def test_no_new_concept_blocks_when_no_stored_hierarchy():
    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenues", "value": 1000.0},
        ]
    )
    llm = _MappingOnlyStubChat()
    node = make_hierarchy_agent_node(_Service([]), chat_llm=llm)
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "no_new_concept": True,
            "bundles": [bundle],
        }
    )
    assert out["status"] == "hierarchy_agent_done"
    assert (out.get("hierarchy_plan") or {}).get("unresolved_statements") == ["income"]
    assert llm.step == 0  # never invokes LLM when there is no stored hierarchy


def test_no_new_concept_maps_aliases_and_skips_genuinely_new_concepts():
    stored = [
        {
            "_id": ObjectId(),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "custom:PollutedOld",
            "path": "404",
            "order_key": "z",
            "parent_concept": None,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "aapl:IPhoneMember",
            "path": "001.001",
            "order_key": "a",
            "parent_concept": "us-gaap:Revenues",
            "dimension_concept": True,
        },
    ]
    service = _Service(stored)
    # _Service._get_concept_repo_by_form_type filters out dim rows in the default helper;
    # expose all stored rows (including stored dim row) to mirror MongoDB repo output.
    service._get_concept_repo_by_form_type = lambda ft: _Repo(stored)

    bundle = _bundle(
        concepts=[
            {
                "concept": "us-gaap:SalesRevenueNet",
                "label": "Net sales",
                "value": 100.0,
            },
            {
                "concept": "us-gaap:BrandNewExpense",
                "label": "Brand New Expense",
                "value": 25.0,
            },
        ],
        dims=[
            {
                "concept": "aapl:IPhoneMember",
                "parent_concept": "us-gaap:Revenues",
                "dimension_data": {
                    "concept_name": "us-gaap:Revenues",
                    "dimensions": {"P": "iPhone"},
                },
            },
            {
                "concept": "aapl:VisionProMember",
                "parent_concept": "us-gaap:Revenues",
                "dimension_data": {
                    "concept_name": "us-gaap:Revenues",
                    "dimensions": {"P": "VisionPro"},
                },
            },
        ],
    )
    llm = _MappingOnlyStubChat(
        decisions=[
            # Even if LLM proposes keep_tag="incoming", --no-new-concept forces keep_tag="stored".
            {
                "concept": "us-gaap:SalesRevenueNet",
                "same_as": "us-gaap:Revenues",
                "keep_tag": "incoming",
            },
        ]
    )
    node = make_hierarchy_agent_node(service, chat_llm=llm)
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "no_new_concept": True,
            "bundles": [bundle],
        }
    )

    assert out["status"] == "hierarchy_agent_done"
    assert (out.get("hierarchy_plan") or {}).get("unresolved_statements") == []
    # Only decide_mapping (+ read-only HTML helpers & finalize) — never hierarchy mutation tools.
    tool_names = {t.name for t in llm.tools}
    assert "decide_mapping" in tool_names
    assert {"propose_hierarchy", "move_row", "remove_row"}.isdisjoint(tool_names)
    # Existing hierarchy must remain completely untouched (no updates, no promotions).
    assert (out.get("hierarchy_plan") or {}).get("existing_updates") == []
    assert out.get("concept_promotions") == []

    # Only the mapped concept survives; genuinely new concept is dropped.
    assert [c["concept"] for c in bundle.concepts] == ["us-gaap:SalesRevenueNet"]
    assert bundle.concepts[0]["_concept_target"] == "us-gaap:Revenues"
    assert bundle.concepts[0]["path"] == "001"
    assert bundle.concepts[0]["order_key"] == "a"

    # Only stored dimensional member survives; new unmapped member is dropped.
    assert [d["concept"] for d in bundle.dimensional_concepts] == ["aapl:IPhoneMember"]
    assert bundle.dimensional_concepts[0]["path"] == "001.001"


def test_persist_node_respects_no_new_concept_skips_promotions_and_passes_flag():
    from gotham.application.filings.steps.persist import make_persist_node

    class _RecordingNormService:
        def __init__(self):
            self.promoted = False
            self.calls = []
            self.last_write_failures = []

        def promote_concept(self, *args, **kwargs):
            self.promoted = True
            return {}

        def persist_statement_bundle(
            self,
            bundle,
            *,
            enforce_allowed_types: bool = True,
            replace_existing: bool = False,
            allow_new_concepts: bool = True,
            **kwargs,
        ) -> bool:
            self.calls.append(
                {
                    "statement_type": bundle.statement_type,
                    "allow_new_concepts": allow_new_concepts,
                }
            )
            return True

    ns = _RecordingNormService()
    persist_node = make_persist_node(ns, enforce_allowed_types=True)
    bundle = _bundle(
        [
            {
                "concept": "us-gaap:Revenues",
                "label": "Revenues",
                "value": 100.0,
                "fact_id": "f1",
                "context_id": "c1",
            }
        ]
    )
    bundle.reporting_period = {
        "fiscal_year": 2026,
        "quarter": 3,
        "start_date": "2026-03-29",
        "end_date": "2026-06-27",
    }
    out = persist_node(
        {
            "cik": "0000320193",
            "no_new_concept": True,
            "bundles": [bundle],
            "html_text": (
                "<html><body>"
                '<xbrli:context id="c1"><xbrli:period>'
                "<xbrli:startDate>2026-03-29</xbrli:startDate>"
                "<xbrli:endDate>2026-06-27</xbrli:endDate>"
                "</xbrli:period></xbrli:context>"
                "<table><tr><td>Revenues</td>"
                '<td><ix:nonFraction id="f1" contextRef="c1" name="us-gaap:Revenues">'
                "100</ix:nonFraction></td></tr></table></body></html>"
            ),
            "concept_promotions": [
                {
                    "statement_type": "income",
                    "form_type": "10-Q",
                    "from_concept": "us-gaap:Revenues",
                    "to_concept": "us-gaap:SalesRevenueNet",
                }
            ],
            "write_decision": {"action": "write", "allowed_statements": ["income"]},
        }
    )
    assert ns.promoted is False
    assert ns.calls == [{"statement_type": "income", "allow_new_concepts": False}]
    assert out["persist_receipt"]["statements_written"] == 1


def test_html_extract_submit_drops_unstored_concepts_when_no_new_concept():
    from gotham.application.filings.agents.html_extract.agent import (
        extract_statements_from_html_agent,
    )

    class _HtmlStubChat:
        def __init__(self):
            self.step = 0

        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            self.step += 1
            if self.step == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "submit_html_statement",
                            "args": {
                                "statement_type": "income",
                                "unit_multiplier": 1000.0,
                                "period_date": "2026-06-30",
                                "items_json": json.dumps(
                                    [
                                        {
                                            "concept": "us-gaap:Revenues",
                                            "label": "Revenues",
                                            "value": 10,
                                        },
                                        {
                                            "concept": "custom:BrandNewLine",
                                            "label": "Brand New Line",
                                            "value": 5,
                                        },
                                    ]
                                ),
                            },
                            "id": "s1",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "finalize_html_extraction",
                        "args": {"result_json": json.dumps({"done": True})},
                        "id": "f1",
                    }
                ],
            )

    extracted = extract_statements_from_html_agent(
        html_text="<html><body><table><tr><td>Revenues</td><td>10</td></tr></table></body></html>",
        accession_number="0001-26-0001",
        ticker="AAPL",
        cik="0000320193",
        form_type="10-Q",
        existing_concepts={
            "income": [
                {
                    "concept": "us-gaap:Revenues",
                    "label": "Revenues",
                    "path": "001",
                    "abstract": False,
                }
            ],
            "balancesheet": [],
            "cashflow": [],
        },
        no_new_concept=True,
        chat_llm=_HtmlStubChat(),
    )
    assert [it["concept"] for it in extracted.get("income", [])] == ["us-gaap:Revenues"]
    assert extracted["income"][0]["value"] == 10_000.0


# ── FA-2 (D-74): the hierarchy step never deletes; persist does, behind the gate ──


class _DeletingColl:
    def __init__(self, docs):
        self.docs = docs
        self.deleted = []

    def find(self, q=None, *a, **k):
        return list(self.docs)

    def delete_many(self, q):
        self.deleted.append(q)
        if isinstance(q, dict) and q.get("_id") == "boom":
            raise RuntimeError("delete failed")


class _DeletingService(_Service):
    def __init__(self, stored):
        super().__init__(stored)
        self.coll = _DeletingColl([s for s in stored if not s.get("dimension_concept")])

    def _get_concept_repo_by_form_type(self, form_type):
        return type("R", (), {"collection": self.coll})()


def _polluted_stored():
    rev, leaked = ObjectId(), ObjectId()
    return (
        rev,
        leaked,
        [
            {
                "_id": rev,
                "concept": "us-gaap:Revenues",
                "path": "001",
                "order_key": "a",
                "dimension_concept": False,
            },
            {
                "_id": leaked,
                "concept": "us-gaap:RetainedEarningsMember",
                "path": "002",
                "order_key": "b",
                "dimension_concept": False,
            },
        ],
    )


def test_fa2_hierarchy_step_records_instead_of_deleting():
    rev, leaked, stored = _polluted_stored()
    service = _DeletingService(stored)
    bundle = _bundle(
        [{"concept": "us-gaap:Revenues", "label": "Revenue", "value": 1.0}]
    )
    node = make_hierarchy_agent_node(
        service,
        chat_llm=_StubChat(
            rows=[{"concept": "us-gaap:Revenues", "parent": None, "position": 0}]
        ),
    )
    out = node(
        {
            "cik": "0000320193",
            "ticker": "AAPL",
            "status": "validated",
            "bundles": [bundle],
        }
    )
    assert service.coll.deleted == []
    assert out["pending_concept_deletions"] == [
        {
            "cik": "0000320193",
            "statement_type": "income",
            "form_type": "10-Q",
            "ids": [leaked],
            "concepts": ["us-gaap:RetainedEarningsMember"],
            "reason": "leaked stockholders' equity roll-forward member",
        }
    ]


def test_fa2_stored_rows_exclude_pending_deletions():
    from gotham.application.filings.steps.hierarchy import _stored_rows_for

    rev, leaked, stored = _polluted_stored()
    service = _DeletingService(stored)
    rows, paths, occupied, *_ = _stored_rows_for(
        service, _bundle([]), exclude_ids={leaked}
    )
    assert [r["_id"] for r in rows] == [rev]
    assert paths == {"us-gaap:Revenues": "001"} and occupied == {"001"}


class _PersistService:
    def __init__(self, fail=False):
        self.coll = _DeletingColl([])
        self.last_write_failures = []

    def _get_concept_repo_by_form_type(self, form_type):
        self.form_type = form_type
        return type("R", (), {"collection": self.coll})()

    def persist_statement_bundle(self, bundle, **kwargs):
        return True


_HTML = (
    "<html><body>"
    '<xbrli:context id="c1"><xbrli:period>'
    "<xbrli:startDate>2026-03-29</xbrli:startDate>"
    "<xbrli:endDate>2026-06-27</xbrli:endDate>"
    "</xbrli:period></xbrli:context>"
    "<table><tr><td>Revenues</td>"
    '<td><ix:nonFraction id="f1" contextRef="c1" name="us-gaap:Revenues">'
    "100</ix:nonFraction></td></tr></table></body></html>"
)


def _persist_state(pending, plan):
    bundle = _bundle(
        [
            {
                "concept": "us-gaap:Revenues",
                "label": "Revenues",
                "value": 100.0,
                "fact_id": "f1",
                "context_id": "c1",
            }
        ]
    )
    bundle.reporting_period = {
        "fiscal_year": 2026,
        "quarter": 3,
        "start_date": "2026-03-29",
        "end_date": "2026-06-27",
    }
    return {
        "cik": "0000320193",
        "bundles": [bundle],
        "html_text": _HTML,
        "pending_concept_deletions": pending,
        "write_plan": plan,
    }


def _pending(ids):
    return [
        {
            "cik": "0000320193",
            "statement_type": "income",
            "form_type": "10-Q",
            "ids": ids,
            "concepts": ["us-gaap:RetainedEarningsMember"],
            "reason": "leaked stockholders' equity roll-forward member",
        }
    ]


def test_fa2_persist_deletes_only_for_allowed_statements():
    from gotham.application.filings.steps.persist import make_persist_node

    leaked = ObjectId()
    ns = _PersistService()
    out = make_persist_node(ns)(
        _persist_state(
            _pending([leaked]), {"action": "write", "statements": ["income"]}
        )
    )
    assert ns.coll.deleted == [{"_id": {"$in": [leaked]}, "cik": "0000320193"}]
    assert ns.form_type == "10-Q"
    assert out["persist_receipt"]["concept_deletions"] == [
        {
            "statement_type": "income",
            "concepts": ["us-gaap:RetainedEarningsMember"],
            "deleted": True,
            "error": None,
        }
    ]

    ns = _PersistService()
    out = make_persist_node(ns)(
        _persist_state(
            _pending([leaked]), {"action": "write", "statements": ["balancesheet"]}
        )
    )
    assert ns.coll.deleted == []

    ns = _PersistService()
    out = make_persist_node(ns)(
        _persist_state(
            _pending([leaked]),
            {"action": "skip", "statements": [], "reason": "blocked"},
        )
    )
    assert ns.coll.deleted == [] and out["status"] == "skipped"


def test_fa2_persist_reports_a_failed_delete(caplog):
    from gotham.application.filings.steps.persist import make_persist_node

    ns = _PersistService()
    ns.coll.delete_many = lambda q: (_ for _ in ()).throw(RuntimeError("delete failed"))
    with caplog.at_level("ERROR"):
        out = make_persist_node(ns)(
            _persist_state(
                _pending([ObjectId()]), {"action": "write", "statements": ["income"]}
            )
        )
    (receipt,) = out["persist_receipt"]["concept_deletions"]
    assert receipt["deleted"] is False and "delete failed" in receipt["error"]
    assert "delete failed" in caplog.text
    assert out["persist_receipt"]["statements_written"] == 1


def test_fa2_failed_stored_read_is_not_treated_as_no_hierarchy(caplog):
    class _BrokenColl:
        def find(self, *a, **k):
            raise RuntimeError("mongo down")

    class _BrokenService(_Service):
        def _get_concept_repo_by_form_type(self, form_type):
            return type("R", (), {"collection": _BrokenColl()})()

    bundle = _bundle(
        [{"concept": "us-gaap:Revenues", "label": "Revenue", "value": 1.0}]
    )
    chat = _StubChat(
        rows=[{"concept": "us-gaap:Revenues", "parent": None, "position": 0}]
    )
    node = make_hierarchy_agent_node(_BrokenService([]), chat_llm=chat)
    with caplog.at_level("ERROR"):
        out = node(
            {
                "cik": "0000320193",
                "ticker": "AAPL",
                "status": "validated",
                "bundles": [bundle],
            }
        )
    assert out["hierarchy_plan"]["decided_by"] == "degraded"
    assert chat.step == 0  # never seeded a fresh hierarchy
    assert "mongo down" in caplog.text


def _broken_hierarchy_node(error):
    class _BrokenColl:
        def find(self, *a, **k):
            raise error

    class _BrokenService(_Service):
        def _get_concept_repo_by_form_type(self, form_type):
            return type("R", (), {"collection": _BrokenColl()})()

    chat = _StubChat(
        rows=[{"concept": "us-gaap:Revenues", "parent": None, "position": 0}]
    )
    node = make_hierarchy_agent_node(_BrokenService([]), chat_llm=chat)
    state = {
        "cik": "0000320193",
        "ticker": "AAPL",
        "status": "validated",
        "bundles": [
            _bundle([{"concept": "us-gaap:Revenues", "label": "Revenue", "value": 1.0}])
        ],
    }
    return node, state


def test_har10_degraded_hierarchy_is_recorded_as_a_failure():
    from gotham.harness.tracing import failures

    got = []
    remove = failures.add_failure_sink(got.append)
    try:
        node, state = _broken_hierarchy_node(RuntimeError("mongo down"))
        out = node(state)
    finally:
        remove()
    assert out["hierarchy_plan"]["decided_by"] == "degraded"
    (rec,) = got
    assert rec.component == "hierarchy" and rec.degraded is True
    assert rec.error_type == "RuntimeError" and rec.ticker == "AAPL"


def test_har10_job_budget_and_cancellation_are_never_degraded():
    import pytest

    from gotham.harness.orchestration.background import BackgroundCancelledError
    from gotham.harness.orchestration.deadline import JobBudgetExceededError

    for exc in (
        JobBudgetExceededError("job deadline exceeded after 1s"),
        BackgroundCancelledError("background task cancelled"),
    ):
        node, state = _broken_hierarchy_node(exc)
        with pytest.raises(type(exc)):
            node(state)


def test_har10_a_failed_agent_loop_is_recorded(monkeypatch):
    from gotham.application.filings.steps import hierarchy as step
    from gotham.domain.errors import AgentProviderError
    from gotham.harness.tracing import failures

    def failing_loop(*a, **k):
        raise AgentProviderError("LLM provider failed at agent call: 402")

    monkeypatch.setattr(step, "run_agent_loop", failing_loop)
    got = []
    remove = failures.add_failure_sink(got.append)
    try:
        node = make_hierarchy_agent_node(
            _Service([]),
            chat_llm=_StubChat(rows=[{"concept": "us-gaap:Revenues", "parent": None}]),
        )
        node(
            {
                "cik": "0000320193",
                "ticker": "AAPL",
                "status": "validated",
                "bundles": [
                    _bundle(
                        [
                            {
                                "concept": "us-gaap:Revenues",
                                "label": "Revenue",
                                "value": 1.0,
                            }
                        ]
                    )
                ],
            }
        )
    finally:
        remove()
    assert [r.component for r in got] == ["hierarchy_agent_loop"]
    assert got[0].error_type == "AgentProviderError" and got[0].degraded is True


class _ForgetfulChat(_StubChat):
    """Leaves a row out on a first load, then adds it when told."""

    def invoke(self, messages):
        self.step += 1
        self.seen = messages
        if self.step in (1, 3):
            rows = self.rows[:1] if self.step == 1 else self.rows
            call = {
                "name": "propose_hierarchy",
                "args": {"rows_json": json.dumps(rows), "dims_json": "[]"},
                "id": f"p{self.step}",
            }
        else:
            call = {
                "name": "finalize_hierarchy",
                "args": {"result_json": json.dumps({"confirmed": True})},
                "id": f"f{self.step}",
            }
        return AIMessage(content="", tool_calls=[call])


def test_first_load_cannot_finalize_with_a_row_missing():
    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenue", "value": 100.0},
            {"concept": "us-gaap:CostOfRevenue", "label": "Cost", "value": 40.0},
        ]
    )
    bundle.abstract_concepts = [
        {"concept": "us-gaap:OperatingExpensesAbstract", "abstract": True}
    ]
    chat = _ForgetfulChat(
        rows=[
            {"concept": "us-gaap:Revenues", "parent": None},
            {"concept": "us-gaap:CostOfRevenue", "parent": None},
        ]
    )
    node = make_hierarchy_agent_node(_Service([]), chat_llm=chat)

    node({"bundles": [bundle], "cik": "0000320193", "ticker": "AAPL"})

    assert any("omitted 1 new item" in str(m.content) for m in chat.seen)
    assert all(item.get("path") for item in bundle.concepts)


def _broken_stored_tree():
    """Stored roots whose order keys repeat ('a' twice), as PLTR income had."""
    docs = [
        {"concept": "us-gaap:Revenues", "path": "001", "order_key": "a"},
        {"concept": "us-gaap:CostOfRevenue", "path": "002", "order_key": "b"},
        {"concept": "us-gaap:ProfitLoss", "path": "003", "order_key": "a"},
    ]
    return [{**d, "parent_concept": None, "dimension_concept": False} for d in docs]


def _lint_tools(docs):
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    stored, sp, occ, idp, idok = _stored_context(docs)
    filing = [{"concept": d["concept"]} for d in docs] + [
        {"concept": "us-gaap:InterestExpense"},
        {"concept": "us-gaap:GrossProfit"},
    ]
    proposal = {"merges": {}, "rows": [], "dims": []}
    tools = build_unified_hierarchy_tools(
        stored,
        filing,
        proposal,
        stored_paths=sp,
        occupied_paths=occ,
        identity_paths=idp,
        identity_order_keys=idok,
        materialize=_materialize,
        statement_type="income",
    )
    return {t.name: t for t in tools}


def test_stored_defects_are_not_findings_for_the_agent():
    """The agent may not redefine stored rows, so their defects are not its
    findings; reporting them made it spend every step and end with no result."""
    tb = _lint_tools(_broken_stored_tree())
    res = tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [{"concept": "us-gaap:InterestExpense", "parent": None, "order": 4}]
            ),
            "dims_json": "[]",
        }
    )
    assert "order keys are not sequential" not in res
    assert "FINDINGS" not in res


def test_a_defect_the_proposal_adds_is_still_a_finding():
    tb = _lint_tools(_broken_stored_tree())
    res = tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {
                        "concept": "us-gaap:GrossProfit",
                        "parent": "us-gaap:Revenues",
                        "order": 1,
                    }
                ]
            ),
            "dims_json": "[]",
        }
    )
    assert "us-gaap:GrossProfit: primary line seems nested" in res


def test_propose_hierarchy_accepts_rows_only_or_dims_only():
    """Either rows_json or dims_json may be omitted without failing tool schema validation."""
    tb = _lint_tools(_broken_stored_tree())
    res_rows = tb["propose_hierarchy"].invoke(
        {
            "rows_json": [
                {"concept": "us-gaap:InterestExpense", "parent": None, "order": 4}
            ]
        }
    )
    assert "Recorded and materialized 1 row(s) and 0 dim(s)." in res_rows
    res_dims = tb["propose_hierarchy"].invoke(
        {
            "dims_json": [
                {
                    "concept": "country:FR",
                    "label": "France",
                    "parent_concept": "us-gaap:Revenues",
                    "parent_header": "custom:RevenueGeographicSegmentation",
                    "position": 0,
                }
            ]
        }
    )
    assert "1 row(s) and 1 dim(s)" in res_dims


def test_completeness_validator_maps_breakdowns_through_merged_parent():
    """Merging an older parent tag into a stored parent satisfies completeness for
    both stored and newly proposed dimensional breakdowns under that parent."""
    rev_id = ObjectId()
    stored_docs = [
        {
            "_id": rev_id,
            "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "custom:RevenueGeographicSegmentation",
            "parent_concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "path": "001.001",
            "order_key": "a",
            "abstract": True,
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "country:US",
            "concept_id": rev_id,
            "parent_concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "parent_header": "custom:RevenueGeographicSegmentation",
            "path": "001.001.001",
            "order_key": "a",
            "dimension_concept": True,
        },
    ]

    class _QueryRepo:
        def __init__(self, docs):
            def _find(q=None, *a, **k):
                q = q or {}
                if q.get("dimension_concept") is True:
                    return [d for d in docs if d.get("dimension_concept")]
                if "dimension_concept" in q:
                    return [d for d in docs if not d.get("dimension_concept")]
                return list(docs)

            self.collection = type("C", (), {"find": staticmethod(_find)})()

    class _DimAwareService:
        def _get_concept_repo_by_form_type(self, _ft):
            return _QueryRepo(stored_docs)

        def _get_value_repo_by_form_type(self, _ft):
            return _Repo(
                [
                    {
                        "concept_id": rev_id,
                        "reporting_period": {
                            "fiscal_year": 2026,
                            "quarter": 3,
                            "end_date": "2026-09-30",
                        },
                    }
                ]
            )

    class _DimsOnlyAfterMergeChat:
        def __init__(self):
            self.step = 0

        def bind_tools(self, tools):
            return self

        def invoke(self, _messages):
            self.step += 1
            if self.step == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "decide_mapping",
                            "args": {
                                "concept_json": {
                                    "concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                                    "same_as": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                                }
                            },
                            "id": "m1",
                        },
                        {
                            "name": "propose_hierarchy",
                            "args": {
                                "dims_json": [
                                    {
                                        "concept": "country:FR",
                                        "label": "France",
                                        "parent_concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                                        "parent_header": "custom:RevenueGeographicSegmentation",
                                        "position": 1,
                                    }
                                ]
                            },
                            "id": "p1",
                        },
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "finalize_hierarchy",
                        "args": {"result_json": {"status": "done"}},
                        "id": "f1",
                    }
                ],
            )

    bundle = _bundle(
        [
            {
                "concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                "label": "Revenue",
                "value": 100.0,
            }
        ],
        dims=[
            {
                "concept": "country:US",
                "label": "United States",
                "parent_concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                "segment_type": "geographic",
                "dimension_data": {"value": 60.0},
            },
            {
                "concept": "country:FR",
                "label": "France",
                "parent_concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                "segment_type": "geographic",
                "dimension_data": {"value": 40.0},
            },
        ],
    )
    bundle.reporting_period = {
        "fiscal_year": 2020,
        "quarter": 3,
        "end_date": "2020-09-30",
    }
    chat = _DimsOnlyAfterMergeChat()
    node = make_hierarchy_agent_node(_DimAwareService(), chat_llm=chat)
    out = node({"bundles": [bundle], "ticker": "PLTR"})

    assert out["hierarchy_plan"]["unresolved_statements"] == []
    assert chat.step == 2
    assert (
        bundle.concepts[0]["_concept_target"]
        == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    )
    assert bundle.concepts[0]["path"] == "001"
    by_dim = {d["concept"]: d for d in bundle.dimensional_concepts}
    assert by_dim["country:US"]["path"] == "001.001.001"
    assert by_dim["country:FR"]["path"].startswith("001.001.")


def test_stored_parent_and_dim_aliases_trigger_zero_llm_fast_path():
    """Once approved merges are stored in company_lines.concepts, repeat filings skip the LLM
    completely and resolve both _concept_target and breakdown paths."""
    rev_id = ObjectId()
    stored_docs = [
        {
            "_id": rev_id,
            "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "line_id": "ln_rev",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId(),
            "concept": "pltr:GovernmentOperatingSegmentMember",
            "line_id": "ln_gov",
            "concept_id": rev_id,
            "parent_concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "parent_header": "custom:RevenueBusinessSegmentSegmentation",
            "path": "001.001.001",
            "order_key": "a",
            "dimension_concept": True,
        },
    ]

    class _QueryRepo:
        def __init__(self, docs):
            def _find(q=None, *a, **k):
                q = q or {}
                if q.get("dimension_concept") is True:
                    return [d for d in docs if d.get("dimension_concept")]
                if "dimension_concept" in q:
                    return [d for d in docs if not d.get("dimension_concept")]
                return list(docs)

            self.collection = type("C", (), {"find": staticmethod(_find)})()

    line_docs = [
        {
            "line_id": "ln_rev",
            "concepts": [
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
            ],
        },
        {"line_id": "ln_gov", "concepts": ["us-gaap:GovernmentMember"]},
    ]

    class _LinesCol:
        @staticmethod
        def find(*_a, **_k):
            return list(line_docs)

    class _TargetDb(dict):
        pass

    class _DimAwareService:
        db_connection = type(
            "Conn", (), {"target_db": _TargetDb(company_lines=_LinesCol())}
        )()

        def _get_concept_repo_by_form_type(self, _ft):
            return _QueryRepo(stored_docs)

        def _get_value_repo_by_form_type(self, _ft):
            return _Repo([])

    class _NeverCalledChat:
        def bind_tools(self, _tools):
            raise AssertionError("fast-path must not invoke the LLM")

    bundle = _bundle(
        [
            {
                "concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                "label": "Revenue",
                "value": 100.0,
            }
        ],
        dims=[
            {
                "concept": "us-gaap:GovernmentMember",
                "label": "Government",
                "parent_concept": "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
                "segment_type": "business",
                "dimension_data": {"value": 55.0},
            }
        ],
    )
    node = make_hierarchy_agent_node(_DimAwareService(), chat_llm=_NeverCalledChat())
    out = node({"bundles": [bundle], "ticker": "PLTR"})

    assert out["hierarchy_plan"]["unresolved_statements"] == []
    assert (
        bundle.concepts[0]["_concept_target"]
        == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    )
    assert bundle.concepts[0]["path"] == "001"
    dim = bundle.dimensional_concepts[0]
    assert dim["_concept_target"] == "pltr:GovernmentOperatingSegmentMember"
    assert dim["path"] == "001.001.001"
    assert dim["parent_header"] == "custom:RevenueBusinessSegmentSegmentation"


def test_get_or_create_concept_persists_merged_alias_on_surviving_concept():
    """Attaching an incoming concept via _concept_target lets the incoming tag name the row (D-213);
    the stored tag becomes an alias."""
    from gotham.application.normalization.service_concepts import ConceptMixin

    existing_id = ObjectId()
    existing_doc = {
        "_id": existing_id,
        "concept": "us-gaap:ProfitLoss",
        "aliases": ["us-gaap:ProfitLoss"],
        "path": "010",
    }
    updates = []

    class _FakeCol:
        def update_one(self, flt, op):
            updates.append((flt, op))

    class _FakeConceptRepo:
        collection = _FakeCol()

        def find_existing(self, _cik, _st, concept_name, **_kw):
            if concept_name == "us-gaap:ProfitLoss":
                return existing_doc
            return None

    class _FakeService(ConceptMixin):
        def __init__(self):
            self.concept_cache = {}

        def _get_concept_repo_by_form_type(self, _ft):
            return _FakeConceptRepo()

        def _get_value_repo_by_form_type(self, _ft):
            return None  # no stored periods: the incoming fact counts as newest

    svc = _FakeService()
    cid = svc._get_or_create_concept(
        "0001321655",
        "cashflow",
        {
            "concept": "us-gaap:NetIncomeLoss",
            "label": "Net loss",
            "_concept_target": "us-gaap:ProfitLoss",
        },
        form_type="10-Q",
    )
    assert cid == existing_id
    # the incoming tag names the row; the stored tag was already listed as an alias
    ((flt, op),) = updates
    assert flt == {"_id": existing_id}
    named = dict(op["$set"])
    assert named == {"concept": "us-gaap:NetIncomeLoss", "label": "Net loss"}


def test_custom_member_stays_a_breakdown_not_a_header():
    """custom:FranceMember (recovered from the HTML) became an abstract header,
    so finalize reported it missing on every retry (PLTR FY2021 Q2)."""
    rows = [{"concept": "us-gaap:Revenues", "parent": None, "order": 1}]
    dims = [
        {"concept": "custom:FranceMember", "parent": "us-gaap:Revenues", "order": 1},
        {
            "concept": "custom:RevenueGeographicSegmentation",
            "parent": "us-gaap:Revenues",
            "order": 2,
        },
    ]
    out_rows, out_dims = _materialize(rows, dims, {})
    assert "custom:FranceMember" in {d["concept"] for d in out_dims}
    assert "custom:FranceMember" not in {r["concept"] for r in out_rows}
    # A grouping header in dims still becomes a header row.
    assert "custom:RevenueGeographicSegmentation" in {r["concept"] for r in out_rows}


def test_custom_line_item_keeps_its_name_but_headers_are_renamed():
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    filing = [
        {"concept": "us-gaap:OtherNonoperatingIncomeExpense", "label": "Other income"},
        {
            "concept": "custom:ChangeInFairValueOfWarrants",
            "label": "Change in fair value of warrants",
            "value": 5.0,
        },
    ]
    proposal = {"merges": {}, "rows": [], "dims": []}
    tools = build_unified_hierarchy_tools(
        [],
        filing,
        proposal,
        materialize=_materialize,
        statement_type="income",
        sec_presentation={},  # a filing with a presentation tree renames headers
    )
    tb = {t.name: t for t in tools}
    tb["propose_hierarchy"].invoke(
        {
            "rows_json": json.dumps(
                [
                    {
                        "concept": "us-gaap:OtherNonoperatingIncomeExpense",
                        "parent": None,
                        "order": 1,
                    },
                    {
                        "concept": "custom:ChangeInFairValueOfWarrants",
                        "parent": "us-gaap:OtherNonoperatingIncomeExpense",
                        "order": 1,
                    },
                    {
                        "concept": "custom:SegmentSegmentation",
                        "parent": "us-gaap:OtherNonoperatingIncomeExpense",
                        "abstract": True,
                        "order": 2,
                    },
                ]
            ),
            "dims_json": "[]",
        }
    )
    names = {r["concept"] for r in proposal["rows"]}
    assert "custom:ChangeInFairValueOfWarrants" in names
    assert "custom:SegmentSegmentation" not in names  # renamed per parent
    assert any(
        n.endswith("Segmentation") and n != "custom:SegmentSegmentation" for n in names
    )


def test_decide_mapping_never_merges_net_income_measures():
    """D-175: ProfitLoss (consolidated) and NetIncomeLoss (attributable) differ."""
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    stored = [
        {"concept": "us-gaap:ProfitLoss", "path": "012", "parent_concept": None},
    ]
    filing = [{"concept": "us-gaap:NetIncomeLoss", "dimension_concept": False}]
    proposal: dict = {}
    tools = {t.name: t for t in build_unified_hierarchy_tools(stored, filing, proposal)}
    res = tools["decide_mapping"].invoke(
        {
            "concept_json": {
                "concept": "us-gaap:NetIncomeLoss",
                "same_as": "us-gaap:ProfitLoss",
            }
        }
    )
    assert res.startswith("Error")
    assert "us-gaap:NetIncomeLoss" not in (proposal.get("merges") or {})


def test_net_income_measures_are_distinct():
    from gotham.domain.concepts.canonical import are_distinct_net_income

    assert are_distinct_net_income("us-gaap:ProfitLoss", "us-gaap:NetIncomeLoss")
    assert not are_distinct_net_income("us-gaap:NetIncomeLoss", "us-gaap:NetIncomeLoss")
    assert not are_distinct_net_income("us-gaap:Revenues", "us-gaap:NetIncomeLoss")
