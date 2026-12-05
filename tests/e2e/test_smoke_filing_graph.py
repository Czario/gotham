"""E2E smoke: the XBRL filing graph, start to finish, fully offline.

normalize → validate → hierarchy agent → decide → persist → guidance, with a
fake normalization service and the router model standing in for every LLM.
Replaces the KB-1 graph tests that needed a live provider.
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

from gotham.application.filings.pipeline import build_filing_graph

_spec = importlib.util.spec_from_file_location(
    "_persist_gate_factories",
    pathlib.Path(__file__).parents[1] / "unit" / "agent" / "test_persist_gate.py",
)
_pg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pg)


FLAT_TREE = [
    {"concept": c, "parent": None, "position": i}
    for i, c in enumerate(
        ["us-gaap:Revenues", "us-gaap:CostOfRevenue", "us-gaap:GrossProfit"]
    )
]


def test_clean_filing_is_saved(router):
    router.payloads["propose_hierarchy"] = FLAT_TREE
    svc = _pg._FakeNormService([_pg._bundle(_pg._income_items())])
    store = _pg._FakeReportStore()
    final = build_filing_graph(svc, report_store=store).invoke(_pg._state())
    assert final["status"] == "saved"
    assert len(svc.persist_calls) == 1
    assert final["validation_report"]["status"] == "pass"
    assert store.saved, "validation report must be recorded"
    assert "finalize_hierarchy" in router.finalize_targets()


def test_hierarchy_agent_without_a_tree_blocks_the_statement(router):
    """Current behavior: a model that finalizes without proposing a tree for a
    new company gets the statement blocked (skip, nothing written)."""
    svc = _pg._FakeNormService([_pg._bundle(_pg._income_items())])
    final = build_filing_graph(svc).invoke(_pg._state())
    assert final["status"] == "skipped"
    assert final["decision"]["blocked"] == ["income"]
    assert svc.persist_calls == []


def test_filing_with_blocking_finding_is_not_written(router, monkeypatch):
    import gotham.infrastructure.config.filings as cfg

    monkeypatch.setattr(cfg, "STRICT_ACCURACY", True)
    svc = _pg._FakeNormService([_pg._bundle(_pg._income_items(gp=999_999))])
    store = _pg._FakeReportStore()
    final = build_filing_graph(svc, report_store=store).invoke(_pg._state())
    assert final["status"] == "skipped"
    assert svc.persist_calls == []
    assert store.decisions[-1]["action"] == "skip"


def test_normalize_failure_ends_the_run(router):
    class _Broken(_pg._FakeNormService):
        def normalize_statement_to_bundle(self, *a, **k):
            raise RuntimeError("bad statement")

    svc = _Broken([])
    final = build_filing_graph(svc).invoke(_pg._state())
    assert final["status"] not in ("saved",)
    assert svc.persist_calls == []
