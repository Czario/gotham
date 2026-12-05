"""Characterization of suspected bugs from docs/refactor/01-audit.md.

Every test here pins CURRENT behavior that is probably wrong.  They pass today.
When a bug is fixed on purpose, the matching test fails: update it to the new
behavior in the same commit and close the entry in
docs/refactor/known-bugs.md (the KB-n id is in each docstring).
"""

from __future__ import annotations

import threading
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import mongomock
import pytest
from bson import ObjectId

from tests.support.fake_llm import ScriptedChatModel, finalize, text, tool_call

# ── earnings pipeline: replace / upsert modes ────────────────────────────────


def test_kb4_replace_flags_are_not_part_of_the_earnings_state_schema():
    """KB-4: the CLI/worker set state['replace'] / state['reload'], but the graph
    state only declares force_replace, which the nodes read."""
    from gotham.application.earnings.state import EarningsAgentState

    keys = set(EarningsAgentState.__annotations__)
    assert "force_replace" in keys
    assert "replace" not in keys
    assert "reload" not in keys


def test_kb4_save_node_ignores_state_replace(monkeypatch):
    """KB-4: a state carrying replace=True still saves with hard_replace=False."""
    from gotham.infrastructure.storage.mongo import earnings_values as normalize
    from gotham.application.earnings.steps import save

    captured = {}

    def fake_upsert(**kwargs):
        captured.update(kwargs)
        return len(kwargs["concept_metrics"])

    monkeypatch.setattr(normalize, "upsert_concept_values", fake_upsert)
    cid = str(ObjectId())
    state = {
        "ticker": "TEST",
        "company_name": "Test Co",
        "cik": "0000000001",
        "status": "extracted",
        "findings": [],
        "concept_metrics": {cid: 100.0},
        "value_metadata_by_id": {cid: {"currency": "USD"}},
        "currency_metadata": {"currency": "USD"},
        "detected_period": {
            "period_type": "quarterly",
            "period_end": "2024-03-31",
            "quarter": 1,
            "period_label": "three months ended March 31, 2024",
            "fiscal_year": 2024,
        },
        "replace": True,
        "reload": True,
    }
    save.mongodb_save_node(state)
    assert captured["hard_replace"] is False


# KB-5 (destructive replace/sweep) needs real MongoDB semantics
# (mongomock lacks UpdateOne(sort=...)): see tests/integration/test_earnings_writes.py.


# ── XBRL CLI: hardcoded database name ────────────────────────────────────────


def test_kb6_scraper_dedup_and_replace_collections_ignore_database_name(
    monkeypatch, tmp_path
):
    """KB-6: dedup and --replace collections are bound to 'normalize_data'
    regardless of DATABASE_NAME; guidance uses DATABASE_NAME."""
    from gotham.interface.cli import sec_scraper as sec_scraper_cli

    monkeypatch.setenv("DATABASE_NAME", "staging_db")
    client = mongomock.MongoClient()
    import pymongo

    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: client)
    monkeypatch.setattr(sec_scraper_cli, "_NormService", MagicMock())
    monkeypatch.setattr(sec_scraper_cli, "_QuarterlyService", MagicMock())
    db_config = MagicMock()
    db_config.connect.return_value = True
    db_config.get_database.return_value = client["staging_db"]

    app = sec_scraper_cli.SECDataScraperApp(
        database_config=db_config, html_download_path=str(tmp_path)
    )
    assert app._cv_annual_col.database.name == "normalize_data"
    assert app._cv_quarterly_col.database.name == "normalize_data"
    assert app._guidance_col.database.name == "staging_db"


# ── normalization: deaccumulation always rejected ────────────────────────────


def test_kb7_quarterly_save_period_data_always_rejects():
    """KB-7: _save_period_data raises before doing anything (gate policy), so
    its body is unreachable; callers still report success."""
    from gotham.application.normalization.quarterly import (
        PeriodBasedFinancialCalculationService,
    )
    from gotham.infrastructure.verification.sec_html_gate import SignVerificationError

    svc = PeriodBasedFinancialCalculationService.__new__(
        PeriodBasedFinancialCalculationService
    )
    with pytest.raises(SignVerificationError):
        svc._save_period_data(MagicMock(), is_calculated=True)


# ── earnings worker: temp-file path handling ─────────────────────────────────


@pytest.mark.parametrize(
    "make_id", [lambda victim: "../" + victim.name, lambda victim: str(victim)]
)
def test_kb8_temporary_filing_cleanup_can_delete_outside_temp_dir(
    monkeypatch, tmp_path, make_id
):
    """KB-8: temporary_filing_id is joined unchecked, so '../x' or an absolute
    path deletes a file outside IR_TEMP_FILINGS_DIR."""
    from gotham.interface.workers import earnings_worker as worker

    temp_dir = tmp_path / "ir-filings"
    temp_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("important")
    monkeypatch.setenv("IR_TEMP_FILINGS_DIR", str(temp_dir))

    worker._cleanup_temporary_filing({"temporary_filing_id": make_id(victim)})
    assert not victim.exists()


# ── earnings LLM layer ───────────────────────────────────────────────────────


def test_kb9_groq_limiter_blocks_forever_when_request_exceeds_tpm(monkeypatch):
    """KB-9: one request estimated above the TPM budget never gets admitted.

    Only the earnings limiter has the bug; the filings one admits oversize
    requests (two separate classes before C5, one class with a flag since)."""
    from gotham.infrastructure.config import earnings as earnings_cfg
    from gotham.infrastructure.config import filings as filings_cfg
    from gotham.infrastructure.llm import factory, rate_limit

    production = factory._earnings_groq_limiter
    assert production._admit_oversize is False
    assert (production._rpm, production._tpm) == (
        earnings_cfg.GROQ_RPM,
        earnings_cfg.GROQ_TPM,
    )
    assert factory._filings_groq_limiter._admit_oversize is True
    assert factory._filings_groq_limiter._tpm == filings_cfg.GROQ_TPM

    limiter = rate_limit.GroqRateLimiter(rpm=30, tpm=100, admit_oversize=False)
    monkeypatch.setattr(rate_limit.time, "sleep", lambda s: None)
    calls = {"n": 0}
    real_monotonic = rate_limit.time.monotonic

    def counting_monotonic():
        calls["n"] += 1
        if calls["n"] > 2000:
            raise TimeoutError("still waiting")
        return real_monotonic()

    monkeypatch.setattr(rate_limit.time, "monotonic", counting_monotonic)
    with pytest.raises(TimeoutError):
        limiter.acquire(estimated_tokens=101)


def test_kb10_llm_cache_wrapper_has_no_bind_tools(monkeypatch):
    """KB-10: with LLM_CACHE=1 build_earnings_chat_llm returns a wrapper without
    bind_tools, so every agent loop crashes with AttributeError."""
    from gotham.infrastructure.config import earnings as earnings_cfg
    from gotham.infrastructure.llm.factory import build_earnings_chat_llm

    monkeypatch.setattr(earnings_cfg, "LLM_CACHE_ENABLED", True)
    chat = build_earnings_chat_llm()
    assert not hasattr(chat, "bind_tools")


# ── agent loops ──────────────────────────────────────────────────────────────


def test_kb12_filings_loop_accepts_text_json_without_running_validator():
    """KB-12: a plain-text reply containing JSON ends the loop and is returned
    even though finalize_validator would reject it."""
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([text('{"decision": "write"}')])
    validator_calls = []

    def reject_everything(parsed):
        validator_calls.append(parsed)
        return "never acceptable"

    out = run_agent_loop(
        "sys", "go", [], chat_llm=llm, finalize_validator=reject_everything
    )
    assert out == {"decision": "write"}
    assert validator_calls == []


def test_kb13_earnings_loop_max_steps_zero_means_default(monkeypatch):
    """KB-13: max_steps=0 silently becomes config.AGENT_MAX_STEPS."""
    from gotham.infrastructure.config import earnings as config
    from gotham.harness.loop import earnings_loop as loop

    llm = ScriptedChatModel([tool_call("nope")], repeat_last=True)
    monkeypatch.setattr(loop, "build_chat_llm", lambda: llm)
    monkeypatch.setattr(config, "AGENT_MAX_STEPS", 5)
    assert loop.run_agent_loop("s", "m", [], max_steps=0) is None
    assert llm.call_count == 5


def test_kb14_memory_keeps_oldest_learnings_and_still_says_remembered(monkeypatch):
    """KB-14: once 30 learnings exist, new ones are dropped but the tool still
    reports 'Remembered'."""
    from gotham.application.earnings import memory

    db = mongomock.MongoClient()["mem"]
    monkeypatch.setattr(memory, "_get_db", lambda: db)
    for i in range(memory._MAX_LEARNINGS):
        assert memory._persist("1", "label_alias", f"alias number {i}") == "Remembered"
    assert memory._persist("1", "label_alias", "the newest alias") == "Remembered"
    stored = [
        x["text"] for x in db[memory._COMPANY_COL].find_one({"cik": "1"})["learnings"]
    ]
    assert len(stored) == memory._MAX_LEARNINGS
    assert "the newest alias" not in stored
    assert stored[0] == "alias number 0"


def test_kb15_derive_fence_regex_does_not_strip_fences():
    """KB-15: the semantic-mapping fence regex matches a literal backslash, so
    it leaves ```json fences in place (the {…} slice rescues it)."""
    import re

    pattern = (
        r"^```(?:json)?\\s*|\\s*```$"  # copied from earnings_agents/agent/derive.py
    )
    fenced = '```json\n{"mappings": []}\n```'
    assert re.sub(pattern, "", fenced).strip() == fenced


@pytest.mark.parametrize(
    "error,expected",
    [
        # shared.hooks formats errors as "<node> raised: <str(exc)>" — no type
        # name — so a TypeError's message never hits the 'typeerror:' pattern.
        ("persist raised: unsupported operand type(s) for +: 'int' and 'str'", None),
        # Only an explicit "TypeError:" text is classified as permanent.
        ("persist raised: TypeError: bad operand", "escalate"),
        # '429' inside an accession number is treated as a rate limit.
        ("persist raised: duplicate accession 0000320193-24-000429", "retry"),
        ("fetch raised: Read timed out", "retry"),
    ],
)
def test_kb16_recovery_classification_is_substring_based(error, expected):
    """KB-16: retry/escalate is decided by substring match on the message."""
    from gotham.harness.orchestration.recovery import _classify_error_deterministically

    result = _classify_error_deterministically(error)
    assert (result or {}).get("action") == expected, result


def test_kb17_calculator_raises_attribute_error_for_unsupported_nodes():
    """KB-17: ast.ParenExpr does not exist, so any unsupported expression yields
    an AttributeError message instead of 'Unsupported expression'."""
    from gotham.application.earnings.tools import build_pi_tools

    calc = next(t for t in build_pi_tools("doc") if t.name == "calculate")
    out = calc.invoke({"expression": "revenue"})
    assert "ParenExpr" in out


def test_kb18_context_overflow_errors_are_retryable_in_earnings_worker():
    """KB-18: a context-length provider error is not in the non-retryable list,
    so the worker re-queues a job that can never succeed."""
    from gotham.interface.workers.earnings_worker import _NON_RETRYABLE_MARKERS

    err = (
        "llm provider failed: badrequesterror: maximum context length is 131072 tokens"
    )
    assert not any(m in err for m in _NON_RETRYABLE_MARKERS)


def test_kb20_hierarchy_agent_enabled_flag_is_not_read_anywhere():
    """KB-20: HIERARCHY_AGENT_ENABLED (env.example, old conftest) is a phantom."""
    root = Path(__file__).resolve().parents[2]
    hits = []
    for pkg in (
        "filings_agent",
        "earnings_agents",
        "shared",
        "core",
        "workers",
        "normalization/src",
    ):
        for p in (root / pkg).rglob("*.py"):
            if "HIERARCHY_AGENT_ENABLED" in p.read_text(errors="ignore"):
                hits.append(str(p))
    assert hits == []


def test_kb21_graph_runner_keeps_every_session(monkeypatch):
    """KB-21: ADKGraphRunner.invoke creates a session per call and never drops it."""
    from gotham.harness.orchestration import legacy_runner as harness

    agent = (
        harness.ADKStepAgent(name="noop", fn=lambda state: {**state, "status": "done"})
        if "fn" in harness.ADKStepAgent.__init__.__code__.co_varnames
        else None
    )
    if agent is None:
        pytest.skip("ADKStepAgent signature changed")
    runner = harness.ADKGraphRunner(
        harness.ADKSequentialAgent(name="g", sub_agents=[agent])
    )
    for i in range(5):
        runner.invoke({"i": i})
    assert len(runner.session_service._sessions) == 5
