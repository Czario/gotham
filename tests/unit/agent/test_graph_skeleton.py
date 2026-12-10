"""P2 — filings-agent graph skeleton.

Locks in the runtime contract: the graph runs ``normalize_bundle → persist`` on
the state, ``with_hooks`` converts node exceptions into a ``failed`` status
that short-circuits to END, and the normalize phase never writes to the DB.
"""

from unittest.mock import Mock
from types import SimpleNamespace

import pytest

from gotham.application.filings.pipeline import build_filing_graph
from gotham.application.filings.steps.normalize import make_normalize_node
from gotham.application.filings.steps.persist import make_persist_node
from gotham.application.filings.state import new_state, state_summary

_HTML = (
    '<xbrli:context id="c"><xbrli:period>'
    "<xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate>"
    "</xbrli:period></xbrli:context>"
    '<xbrli:context id="b"><xbrli:period><xbrli:instant>2024-12-31</xbrli:instant>'
    "</xbrli:period></xbrli:context>"
    '<table><tr><td><ix:nonFraction id="income" name="us-gaap:Revenues" '
    'contextRef="c">1</ix:nonFraction></td>'
    '<td><ix:nonFraction id="balancesheet" name="us-gaap:Assets" '
    'contextRef="b">1</ix:nonFraction></td></tr></table>'
)


def _bundle(statement_type):
    return SimpleNamespace(
        statement_type=statement_type,
        reporting_period={"end_date": "2024-12-31", "fiscal_year": 2024},
        concepts=[
            {
                "concept": "us-gaap:Revenues"
                if statement_type == "income"
                else "us-gaap:Assets",
                "fact_id": statement_type,
                "context_id": "c" if statement_type == "income" else "b",
                "value": 1,
            }
        ],
        values=[],
        comparative_periods=[],
    )


class FakeNormService:
    """Records compute/persist calls and simulates bundle production."""

    def __init__(self, *, produce=True, persist_ok=True, raise_in_normalize=False):
        self._produce = produce
        self._persist_ok = persist_ok
        self._raise_in_normalize = raise_in_normalize
        self.normalize_calls = []
        self.persist_calls = []
        self.persist_calls_during_normalize = 0

    def normalize_statement_to_bundle(self, statement_doc, filing_doc, company_doc):
        if self._raise_in_normalize:
            raise RuntimeError("boom")
        # If the node wrote during compute, this proves the split is broken.
        self.persist_calls_during_normalize += len(self.persist_calls)
        self.normalize_calls.append(statement_doc)
        if not self._produce:
            return None
        return _bundle(statement_doc.get("statement_type"))

    def persist_statement_bundle(self, bundle, *, enforce_allowed_types=True, **kwargs):
        self.persist_calls.append((bundle, enforce_allowed_types))
        return self._persist_ok


def _state(**overrides):
    defaults = dict(
        cik="0000320193",
        ticker="AAPL",
        company_name="Apple Inc.",
        form_type="10-K",
        accession_number="0000320193-24-000123",
        statement_docs=[
            {"statement_type": "income"},
            {"statement_type": "balancesheet"},
        ],
        filing_doc={"form_type": "10-K"},
        company_doc={"cik": "0000320193", "name": "Apple Inc."},
    )
    defaults.update(overrides)
    state = new_state(**defaults)
    state["html_text"] = _HTML
    return state


# ── graph happy path ────────────────────────────────────────────────────────


def test_graph_runs_normalize_then_persist():
    svc = FakeNormService()
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "saved"
    assert len(svc.normalize_calls) == 2
    assert len(svc.persist_calls) == 2
    assert final["persist_receipt"] == {
        "statements_written": 2,
        "statements_total": 2,
        "statements_skipped": [],
        "cik": "0000320193",
        "accession_number": "0000320193-24-000123",
        "blocking_findings": 0,
        "dropped_concepts": {},
        "promotions": [],
        "concept_deletions": [],
        "write_errors": [],
        "breakdowns_missing": 0,
        "revisions_recorded": [],
        "action": "write",
        "decided_by": "policy",
        "decision_reason": "validation passed",
    }


def test_normalize_phase_is_not_a_writer():
    """The compute node must never call the persist API."""
    svc = FakeNormService()
    node = make_normalize_node(svc)

    state = node(_state())

    assert state["status"] == "normalized"
    assert svc.persist_calls == []
    assert svc.persist_calls_during_normalize == 0


def test_persist_node_receives_enforce_allowed_types_flag():
    svc = FakeNormService()
    node = make_persist_node(svc, enforce_allowed_types=False)

    state = _state()
    state["bundles"] = [_bundle("income")]
    node(state)

    assert svc.persist_calls == [(state["bundles"][0], False)]


# ── short-circuit / failure handling ────────────────────────────────────────


def test_no_bundles_short_circuits_before_persist():
    svc = FakeNormService(produce=False)
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "failed"
    assert final["error"] == "normalize_bundle produced no bundles"
    assert svc.persist_calls == []  # persist never ran


def test_persist_writing_nothing_is_non_fatal():
    """A statement that writes nothing must not block the filing."""
    svc = FakeNormService(persist_ok=False)
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "skipped"  # never "failed"
    assert final["error"] is None
    assert final["persist_receipt"]["statements_written"] == 0
    assert len(svc.persist_calls) == 2  # attempted, wrote nothing


def test_node_exception_is_converted_to_failed_status():
    """with_hooks turns a node exception into status=failed + error."""
    svc = FakeNormService(raise_in_normalize=True)
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "failed"
    assert "normalize_bundle_node raised" in (final["error"] or "")
    assert svc.persist_calls == []


# ── state helpers ───────────────────────────────────────────────────────────


def test_new_state_defaults():
    state = new_state(cik="123", form_type="10-Q")
    assert state["status"] == "pending"
    assert state["ticker"] == "123"  # falls back to cik
    assert state["statement_docs"] == []
    assert state["filing_doc"] == {}


def test_state_summary_is_log_friendly():
    final = build_filing_graph(FakeNormService()).invoke(_state())
    summary = state_summary(final)

    assert summary["status"] == "saved"
    assert summary["bundles"] == 2
    assert summary["statement_docs"] == 2
    assert "bundles_" not in summary  # no raw payloads


# ── hierarchy / write defects must never block the DB write ─────────────────


def test_statement_write_exception_is_non_fatal_and_skips_only_that_statement():
    """A raise while writing one statement must not fail the filing — the other
    statements are still written and the defect is reported in the receipt."""

    class _Bundle:
        def __init__(self, statement_type):
            self.statement_type = statement_type
            self.concepts = _bundle(statement_type).concepts
            self.reporting_period = {"end_date": "2024-12-31", "fiscal_year": 2024}
            self.values = []
            self.comparative_periods = []

    class _OneStatementRaises(FakeNormService):
        def normalize_statement_to_bundle(self, statement_doc, filing_doc, company_doc):
            self.normalize_calls.append(statement_doc)
            return _Bundle(statement_doc["statement_type"])

        def persist_statement_bundle(
            self, bundle, *, enforce_allowed_types=True, **kwargs
        ):
            self.persist_calls.append((bundle, enforce_allowed_types))
            if bundle.statement_type == "income":
                raise ValueError("hierarchy placement blew up")
            return True

    svc = _OneStatementRaises()
    graph = build_filing_graph(svc)
    final = graph.invoke(_state())

    assert final["status"] == "saved"  # NOT failed
    assert final["persist_receipt"]["statements_written"] == 1
    errors = final["persist_receipt"]["write_errors"]
    assert len(errors) == 1
    assert errors[0]["statement_type"] == "income"
    assert "hierarchy placement blew up" in errors[0]["error"]


def test_per_concept_write_defects_are_surfaced_not_blocking():
    """Per-item defects recorded by the service end up in the receipt while the
    statement still counts as written."""

    class _RecordsDefect(FakeNormService):
        def persist_statement_bundle(
            self, bundle, *, enforce_allowed_types=True, **kwargs
        ):
            self.persist_calls.append((bundle, enforce_allowed_types))
            # The real service records defects here instead of raising.
            self.last_write_failures = [
                {
                    "concept": "us-gaap:Weird",
                    "stage": "concept",
                    "error": "insert rejected",
                }
            ]
            return True

    svc = _RecordsDefect()
    final = build_filing_graph(svc).invoke(_state())

    assert final["status"] == "saved"
    assert final["persist_receipt"]["statements_written"] == 2
    assert [e["concept"] for e in final["persist_receipt"]["write_errors"]] == [
        "us-gaap:Weird",
        "us-gaap:Weird",
    ]


def test_hierarchy_node_failure_degrades_instead_of_blocking(monkeypatch):
    """If the hierarchy node raises, the graph must still reach persist."""
    from gotham.application.filings.steps import hierarchy as ha

    def _boom(*_a, **_k):
        raise RuntimeError("stored tree unreadable")

    monkeypatch.setattr(ha, "_stored_rows_for", _boom)

    svc = FakeNormService()
    final = build_filing_graph(svc).invoke(_state())

    assert final["status"] == "saved"
    assert len(svc.persist_calls) == 2
    assert (final.get("hierarchy_plan") or {}).get("decided_by") == "degraded"
