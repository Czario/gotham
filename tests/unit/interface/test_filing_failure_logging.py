"""Failure logs name the real cause, not the guidance cancel it triggers.

A filing run that fails cancels its background guidance pass. That cancel is
expected: the guidance node logs it at debug level, with no warning. The
worker's "Failed filing" line carries the failing step and its reason.
"""

from __future__ import annotations

import logging
from datetime import date
from types import SimpleNamespace

import gotham.harness.loop.filings_loop as filings_loop
from gotham.application.guidance import node
from gotham.harness.orchestration.background import BackgroundCancelledError
from gotham.interface.cli.scraper_agent_write import agent_outcome
from gotham.interface.workers.xbrl_worker import _failure_detail


def _guidance_node(monkeypatch, loop):
    settings = SimpleNamespace(
        GUIDANCE_ENABLED=True, GUIDANCE_LLM_ENABLED=True, GUIDANCE_MAX_RECORDS=15
    )
    runtime = node.GuidanceRuntime(settings=settings, mda_provider=lambda s: "MD&A")
    monkeypatch.setattr(node.RUNTIME, "get", lambda: runtime)
    period = SimpleNamespace(
        period_type="quarterly",
        period_end=date(2026, 9, 30),
        fiscal_year=2026,
        quarter=3,
    )
    monkeypatch.setattr(node, "filing_period", lambda state: period)
    monkeypatch.setattr(node, "format_period_label", lambda p: "FY 2026 Q3")
    monkeypatch.setattr(filings_loop, "run_agent_loop", loop)
    return node.make_guidance_extract_node()


def test_cancelled_guidance_pass_is_not_a_warning(monkeypatch, caplog):
    def cancelled(*args, **kwargs):
        raise BackgroundCancelledError("background task cancelled")

    extract = _guidance_node(monkeypatch, cancelled)
    with caplog.at_level(logging.DEBUG, logger=node.logger.name):
        out = extract({"cik": "0001321655", "ticker": "PLTR"})

    assert out["guidance_records"] == []
    assert out["guidance_extract"]["status"] == "error"
    assert "cancelled" in out["guidance_extract"]["error"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_other_guidance_errors_still_warn(monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("provider down")

    extract = _guidance_node(monkeypatch, broken)
    with caplog.at_level(logging.WARNING, logger=node.logger.name):
        extract({"cik": "0001321655", "ticker": "PLTR"})

    assert any("agent pass failed" in r.getMessage() for r in caplog.records)


def test_failure_detail_names_step_and_reason():
    detail = _failure_detail(
        {
            "status": "failed",
            "step": "validate_node",
            "action": None,
            "reason": "balance sheet does not balance",
        }
    )
    assert detail == "the validate step failed: balance sheet does not balance"


def test_failure_detail_includes_decision():
    detail = _failure_detail(
        {"status": "skipped", "action": "skip", "reason": "3 blocking findings"}
    )
    assert detail == "the filing was not written (decision: skip): 3 blocking findings"


def test_failure_detail_without_outcome():
    assert "before the filing agent ran" in _failure_detail(None)


def test_failed_step_error_beats_decide_reason():
    # PLTR: decide approved the write, then persist refused it.
    outcome = agent_outcome(
        {
            "status": "failed",
            "error": "Cannot run a pre-write replacement while SEC cell "
            "verification is incomplete",
            "decision": {"action": "write", "reason": "validation passed"},
            "_issues": [{"node": "persist_node", "kind": "semantic"}],
        }
    )
    assert outcome["step"] == "persist_node"
    assert outcome["action"] == "write"
    assert outcome["reason"].startswith("Cannot run a pre-write replacement")


def test_skip_keeps_decide_reason():
    outcome = agent_outcome(
        {
            "status": "skipped",
            "decision": {"action": "skip", "reason": "3 blocking findings"},
        }
    )
    assert outcome["step"] is None
    assert outcome["reason"] == "3 blocking findings"
