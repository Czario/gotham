"""EA-6 (D-96): staged learnings are committed only after the values save."""

from __future__ import annotations

import mongomock
import pytest

from gotham.application.earnings import memory as mem
from gotham.application.earnings.steps.save import mongodb_save_node
from gotham.harness.tracing import failures
from gotham.harness.tracing.usage import run_context
from gotham.infrastructure.storage.mongo import earnings_values

PENDING = [{"id": "label_alias:0123456789", "type": "label_alias", "text": "x"}]


def _state(**kw):
    state = {
        "ticker": "TEST",
        "company_name": "Test Co",
        "status": "extracted",
        "findings": [],
        "currency_metadata": {"currency": "USD"},
        "cik": "000123",
        "accession_number": "0000000123-26-000001",
        "concept_metrics": {"abc": 1.0},
        "detected_period": {
            "period_type": "quarterly",
            "period_end": "2026-06-30",
            "quarter": 2,
            "fiscal_year": 2026,
            "period_label": "Three Months Ended June 30, 2026",
        },
        "pending_memory": list(PENDING),
    }
    state.update(kw)
    return state


@pytest.fixture
def db(monkeypatch):
    database = mongomock.MongoClient()["mem"]
    monkeypatch.setattr(mem, "_get_db", lambda: database)
    return database


def _learnings(db):
    return (db[mem._COMPANY_COL].find_one({"cik": "000123"}) or {}).get(
        "learnings"
    ) or []


def test_learnings_are_committed_after_a_successful_save(db, monkeypatch):
    monkeypatch.setattr(earnings_values, "upsert_concept_values", lambda **kw: 1)
    with run_context("run-ea6"):
        out = mongodb_save_node(_state())
    assert out["status"] == "saved"
    (learning,) = _learnings(db)
    assert learning["source"] == {
        "run_id": "run-ea6",
        "ticker": "TEST",
        "accession_number": "0000000123-26-000001",
        "period": "Three Months Ended June 30, 2026",
    }


def test_a_failed_save_commits_nothing(db, monkeypatch):
    def boom(**kw):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(earnings_values, "upsert_concept_values", boom)
    assert mongodb_save_node(_state())["status"] == "failed"
    assert _learnings(db) == []


def test_a_refused_save_commits_nothing(db):
    state = _state(findings=[{"type": "x", "severity": "high", "message": "bad"}])
    assert mongodb_save_node(state)["status"] == "failed"
    assert _learnings(db) == []


def test_a_commit_error_is_recorded_and_the_save_stands(monkeypatch):
    monkeypatch.setattr(earnings_values, "upsert_concept_values", lambda **kw: 1)

    def broken_db():
        raise RuntimeError("memory db down")

    monkeypatch.setattr(mem, "_get_db", broken_db)
    got = []
    remove = failures.add_failure_sink(got.append)
    try:
        out = mongodb_save_node(_state())
    finally:
        remove()
    assert out["status"] == "saved"
    assert [r.component for r in got] == ["memory_commit"]


def test_nothing_pending_touches_no_memory(monkeypatch):
    monkeypatch.setattr(earnings_values, "upsert_concept_values", lambda **kw: 1)

    def no_db():
        raise AssertionError("memory must not be touched")

    monkeypatch.setattr(mem, "_get_db", no_db)
    assert mongodb_save_node(_state(pending_memory=[]))["status"] == "saved"


def test_extraction_returns_what_the_agent_staged(db, monkeypatch):
    from gotham.application.earnings.agents import extraction
    from gotham.infrastructure.config import earnings as cfg

    monkeypatch.setattr(cfg, "MEMORY_ENABLED", True)
    db[mem._COMPANY_COL].insert_one(
        {
            "cik": "000123",
            "learnings": [{"id": "a", "type": "layout", "text": "In EX-99.1"}],
        }
    )
    seen = {}

    def fake_loop(**kw):
        seen["prompt"] = kw.get("system_prompt", "")
        tools = {t.name: t for t in kw["tools"]}
        tools["remember_alias"].invoke(
            {"filing_label": "Net sales", "canonical": "Revenue"}
        )
        return {
            "__currency__": "USD",
            "__scale__": "millions",
            "__company_name__": "Test Co",
            "__evidence__": {},
            "__missing__": "",
        }

    monkeypatch.setattr(extraction, "run_agent_loop", fake_loop)
    sample = "EXHIBIT 99.1\nTest Co results\nThree Months Ended June 30, 2026\n"
    state = _state(
        raw_text=sample,
        document_map=[{"exhibit": "EX-99.1", "line_start": 1, "line_end": 4}],
        target_statements=["income"],
        target_concepts=[],
        recent_concept_ids=[],
        calculated_concepts=[],
    )
    out = extraction._run_extraction_pass(state, sample, [])
    assert [i["type"] for i in out["pending_memory"]] == ["label_alias"]
    assert "In EX-99.1" in seen["prompt"]  # recalled hint injected
    assert len(_learnings(db)) == 1  # nothing new written during the run
