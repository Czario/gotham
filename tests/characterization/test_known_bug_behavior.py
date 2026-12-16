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


def test_kb6_fixed_scraper_dedup_and_replace_collections_use_database_name(
    monkeypatch, tmp_path
):
    """KB-6 fixed (D-111): dedup and --replace collections were bound to
    'normalize_data' whatever DATABASE_NAME said, while the normalizer wrote
    to DATABASE_NAME; a staging run read and deleted production rows. All
    three now use DATABASE_NAME."""
    from gotham.interface.cli import scraper_app
    from gotham.interface.cli import sec_scraper as sec_scraper_cli

    monkeypatch.setenv("DATABASE_NAME", "staging_db")
    client = mongomock.MongoClient()
    import pymongo

    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: client)
    monkeypatch.setattr(scraper_app, "_NormService", MagicMock())
    monkeypatch.setattr(scraper_app, "_QuarterlyService", MagicMock())
    db_config = MagicMock()
    db_config.connect.return_value = True
    db_config.get_database.return_value = client["staging_db"]

    app = sec_scraper_cli.SECDataScraperApp(
        database_config=db_config, html_download_path=str(tmp_path)
    )
    assert app._cv_annual_col.database.name == "staging_db"
    assert app._cv_quarterly_col.database.name == "staging_db"
    assert app._guidance_col.database.name == "staging_db"


# ── normalization: deaccumulation always rejected ────────────────────────────


def test_kb7_fixed_save_period_data_withholds_only_unverified_values(mocker):
    """KB-7 fixed (D6, D-134): _save_period_data no longer raises for every
    call. A value with no gate evidence is withheld (nothing is written); a
    value whose inputs passed the gate is written with its ``derived`` record."""
    from bson import ObjectId

    from gotham.application.normalization.quarterly import (
        PeriodBasedFinancialCalculationService,
        PeriodData,
    )

    svc = PeriodBasedFinancialCalculationService.__new__(
        PeriodBasedFinancialCalculationService
    )
    coll = MagicMock()
    coll.find_one.return_value = None
    svc.quarterly_value_repo = MagicMock(collection=coll)
    svc._find_concept_in_any_collection = MagicMock(return_value={"_id": ObjectId()})
    svc._get_or_set_canonical_period_date = MagicMock(return_value="2024-06-30")

    def period(evidence):
        return PeriodData(
            fiscal_year=2024,
            period_date="2024-06-30",
            form_type="10-Q",
            filing_id=ObjectId(),
            statement_id=ObjectId(),
            reporting_period={
                "fiscal_year": 2024,
                "quarter": 2,
                "period_date": "2024-06-30",
                "_cik": "0000000001",
                "_statement_type": "cashflow",
                "accession_number": "0000000001-24-000002",
            },
            values={"us-gaap:X_2024-06-30": 5.0},
            evidence={"us-gaap:X_2024-06-30": evidence},
        )

    log = mocker.patch("gotham.application.normalization.quarterly.logger")
    svc._save_period_data(period(None), is_calculated=True)
    coll.insert_one.assert_not_called()
    # every value withheld: this used to end in "Error saving period data"
    log.error.assert_not_called()
    log.warning.assert_called_once()

    svc._save_period_data(period({"fact_id": "f1"}), is_calculated=True)
    (doc,), _ = coll.insert_one.call_args
    assert doc["derived"]["method"] == "as_reported"
    assert doc["derived"]["inputs"][0]["evidence"] == {"fact_id": "f1"}


# ── earnings worker: temp-file path handling ─────────────────────────────────


# KB-8 fixed (SEC-3, D-71): the id must be "<uuid>.pdf" and its resolved path
# must stay inside IR_TEMP_FILINGS_DIR; anything else is never read or deleted.
_UUID_PDF = "3f2b8c1e-9a4d-4e6f-8b7a-1c2d3e4f5a6b.pdf"


@pytest.mark.parametrize(
    "make_id",
    [
        lambda victim: "../" + victim.name,
        lambda victim: str(victim),
        lambda victim: "../" + _UUID_PDF,
        lambda victim: "sub/" + _UUID_PDF,
        lambda victim: _UUID_PDF.replace(".pdf", ".txt"),
        lambda victim: _UUID_PDF + "\n",
        lambda victim: "",
    ],
    ids=["dotdot", "absolute", "dotdot-uuid", "subdir", "not-pdf", "newline", "empty"],
)
def test_kb8_fixed_cleanup_refuses_ids_outside_temp_dir(monkeypatch, tmp_path, make_id):
    from gotham.interface.workers import earnings_worker as worker

    temp_dir = tmp_path / "ir-filings"
    (temp_dir / "sub").mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("important")
    (tmp_path / _UUID_PDF).write_text("outside")
    (temp_dir / "sub" / _UUID_PDF).write_text("nested")
    monkeypatch.setenv("IR_TEMP_FILINGS_DIR", str(temp_dir))

    worker._cleanup_temporary_filing({"temporary_filing_id": make_id(victim)})
    assert victim.read_text() == "important"
    assert (tmp_path / _UUID_PDF).exists()
    assert (temp_dir / "sub" / _UUID_PDF).exists()


def test_kb8_fixed_symlink_out_of_temp_dir_is_refused(monkeypatch, tmp_path):
    from gotham.interface.workers import earnings_worker as worker

    temp_dir = tmp_path / "ir-filings"
    temp_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("important")
    (temp_dir / _UUID_PDF).symlink_to(victim)
    monkeypatch.setenv("IR_TEMP_FILINGS_DIR", str(temp_dir))

    worker._cleanup_temporary_filing({"temporary_filing_id": _UUID_PDF})
    assert victim.read_text() == "important"


@pytest.mark.parametrize("name", [_UUID_PDF, _UUID_PDF.upper().replace(".PDF", ".pdf")])
def test_kb8_fixed_valid_upload_is_still_deleted(monkeypatch, tmp_path, name):
    from gotham.interface.workers import earnings_worker as worker

    temp_dir = tmp_path / "ir-filings"
    temp_dir.mkdir()
    (temp_dir / name).write_text("%PDF")
    monkeypatch.setenv("IR_TEMP_FILINGS_DIR", str(temp_dir))

    worker._cleanup_temporary_filing({"temporary_filing_id": name})
    assert not (temp_dir / name).exists()


def test_kb8_fixed_invalid_id_fails_the_job_without_retry(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from gotham.harness.orchestration.failure_rules import job_is_retryable
    from gotham.interface.workers import earnings_worker as worker

    monkeypatch.setenv("IR_TEMP_FILINGS_DIR", str(tmp_path))
    pub = MagicMock()
    monkeypatch.setattr(worker, "WorkerProgressPublisher", lambda *a, **k: pub)
    monkeypatch.setattr(
        "gotham.infrastructure.storage.mongo.earnings_values.get_company_by_ticker",
        lambda t: {"cik": "0000000001", "name": "Acme"},
    )
    graph = MagicMock()
    payload = {
        "ticker": "ACME",
        "filing_type": "8-K",
        "temporary_filing_id": "../etc/passwd",
    }
    assert worker._process_payload(graph, payload) is False
    graph.invoke.assert_not_called()
    assert payload["last_error"].startswith("invalid temporary_filing_id")
    assert job_is_retryable(payload["last_error"]) is False
    pub.close.assert_called_once()


def test_kb8_fixed_valid_id_keeps_the_unresolved_path(monkeypatch, tmp_path):
    from gotham.interface.workers import earnings_worker as worker

    monkeypatch.setenv("IR_TEMP_FILINGS_DIR", str(tmp_path / "x" / ".." / "ir"))
    (tmp_path / "ir").mkdir()
    assert (
        worker._temporary_filing_path(_UUID_PDF)
        == tmp_path / "x" / ".." / "ir" / _UUID_PDF
    )


# ── earnings LLM layer ───────────────────────────────────────────────────────


def test_kb9_fixed_oversize_request_is_admitted_by_both_limiters(monkeypatch):
    """KB-9 fixed (EA-3, D-75): a request estimated above the TPM budget is
    admitted (reservation clamped to the budget) instead of waiting forever;
    the earnings limiter now behaves like the filings one (one class, no flag)."""
    from gotham.infrastructure.config import earnings as earnings_cfg
    from gotham.infrastructure.config import filings as filings_cfg
    from gotham.infrastructure.llm import factory, rate_limit

    assert (
        factory._earnings_groq_limiter._rpm,
        factory._earnings_groq_limiter._tpm,
    ) == (
        earnings_cfg.GROQ_RPM,
        earnings_cfg.GROQ_TPM,
    )
    assert factory._filings_groq_limiter._tpm == filings_cfg.GROQ_TPM
    assert not hasattr(factory._earnings_groq_limiter, "_admit_oversize")

    sleeps = []
    monkeypatch.setattr(rate_limit.time, "sleep", sleeps.append)
    limiter = rate_limit.GroqRateLimiter(rpm=30, tpm=100)
    entry = limiter.acquire(
        estimated_tokens=15_800
    )  # the indexer prompt vs a 100 budget
    assert entry[1] == 100 and sleeps == []
    second = limiter.acquire(estimated_tokens=50)  # budget full: waits at most 3 cycles
    assert second[1] == 50 and len(sleeps) == 3


def test_kb10_fixed_earnings_cache_wrapper_binds_tools(monkeypatch, tmp_path):
    """KB-10 fixed (EA-4, D-75): with LLM_CACHE=1 the earnings chat model is the
    same tool-capable cache wrapper as filings, so agent loops can bind tools."""
    from gotham.infrastructure.config import earnings as earnings_cfg
    from gotham.infrastructure.llm.cache import CachedLLM
    from gotham.infrastructure.llm.factory import build_earnings_chat_llm

    monkeypatch.setattr(earnings_cfg, "LLM_CACHE_ENABLED", True)
    monkeypatch.setattr(earnings_cfg, "LLM_CACHE_DIR", str(tmp_path / "c"))
    chat = build_earnings_chat_llm()
    assert isinstance(chat, CachedLLM)
    assert callable(chat.bind_tools)


# ── agent loops ──────────────────────────────────────────────────────────────


def test_kb12_fixed_text_json_cannot_bypass_the_validator():
    """KB-12 fixed (HAR-4, D-85): a plain-text JSON reply no longer ends the
    filings loop at once, and recovered JSON must pass finalize_validator."""
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([text('{"decision": "write"}')], repeat_last=True)
    validator_calls = []

    def reject_everything(parsed):
        validator_calls.append(parsed)
        return "never acceptable"

    out = run_agent_loop(
        "sys", "go", [], chat_llm=llm, finalize_validator=reject_everything
    )
    assert out is None
    assert validator_calls == [{"decision": "write"}]
    assert llm.call_count == 3  # nudged like any non-resolving turn


def test_kb13_earnings_loop_max_steps_zero_means_default(monkeypatch):
    """KB-13: max_steps=0 silently becomes config.AGENT_MAX_STEPS."""
    from gotham.infrastructure.config import earnings as config
    from gotham.harness.loop import earnings_loop as loop

    llm = ScriptedChatModel([tool_call("nope")], repeat_last=True)
    monkeypatch.setattr(loop, "build_chat_llm", lambda: llm)
    monkeypatch.setattr(config, "AGENT_MAX_STEPS", 5)
    assert loop.run_agent_loop("s", "m", [], max_steps=0) is None
    assert llm.call_count == 5


def test_kb14_fixed_full_memory_keeps_the_newest(monkeypatch):
    """KB-14 fixed (EA-6, D-96): a full memory evicts its OLDEST learning."""
    from gotham.application.earnings import memory

    db = mongomock.MongoClient()["mem"]
    monkeypatch.setattr(memory, "_get_db", lambda: db)
    items = [
        {
            "id": f"label_alias:{i:010d}",
            "type": "label_alias",
            "text": f"alias number {i}",
        }
        for i in range(memory._MAX_LEARNINGS)
    ] + [
        {
            "id": "label_alias:newest0000",
            "type": "label_alias",
            "text": "the newest alias",
        }
    ]
    memory.commit_learnings("1", items)
    stored = [
        x["text"] for x in db[memory._COMPANY_COL].find_one({"cik": "1"})["learnings"]
    ]
    assert len(stored) == memory._MAX_LEARNINGS
    assert stored[-1] == "the newest alias" and "alias number 0" not in stored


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
    "exc,expected",
    [
        (TypeError("unsupported operand type(s) for +: 'int' and 'str'"), "escalate"),
        (ValueError("duplicate accession 0000320193-24-000429"), None),
        (TimeoutError("Read timed out"), "retry"),
    ],
)
def test_kb16_fixed_recovery_classifies_by_exception_type(exc, expected):
    """KB-16 fixed (HAR-7, D-87): the exception's type decides, never a
    substring of its message ('429' in an accession number is no rate limit)."""
    from gotham.harness.orchestration.failure_rules import classify_exception

    assert (classify_exception(exc) or {}).get("action") == expected


@pytest.mark.parametrize(
    ("expression", "node"),
    [("revenue", "Name"), ("f(2)", "Call"), ("1 if 2 else 3", "IfExp")],
)
def test_kb17_fixed_calculator_reports_the_unsupported_expression(expression, node):
    """KB-17 fixed (D-113): an unsupported expression used to yield an
    AttributeError about the nonexistent ``ast.ParenExpr``; it now says
    which expression is unsupported, as the filings calculator does."""
    from gotham.application.earnings.tools import build_pi_tools

    calc = next(t for t in build_pi_tools("doc") if t.name == "calculate")
    out = calc.invoke({"expression": expression})
    assert f"unsupported expression: {node}" in out
    assert "ParenExpr" not in out
    assert calc.invoke({"expression": "(2 + 3) * 4"}) == "20"


@pytest.mark.parametrize(
    "err",
    [
        "llm provider failed: badrequesterror: maximum context length is 131072 tokens",
        "AgentContextOverflowError: LLM context window exceeded at agent call: ...",
        "Error code: 400 - {'error': {'code': 'context_length_exceeded'}}",
    ],
)
def test_kb18_fixed_context_overflow_is_not_retried(err):
    """KB-18 fixed (HAR-3, D-76): a context overflow can never succeed on a
    re-run, so the earnings worker dead-letters it at once."""
    from gotham.harness.orchestration.failure_rules import job_is_retryable

    assert job_is_retryable(err) is False


def test_kb20_fixed_hierarchy_agent_enabled_flag_is_gone():
    """KB-20 fixed (FA-5, D-109): HIERARCHY_AGENT_ENABLED was documented in
    env.example and set by the test env but read nowhere; it is deleted. The
    old version of this test scanned pre-refactor package paths, so after the
    moves it passed without looking at any code."""
    root = Path(__file__).resolve().parents[2]
    scanned = list((root / "src" / "gotham").rglob("*.py"))
    assert len(scanned) > 100  # it looks at the real code
    hits = [
        str(p)
        for p in scanned
        if "HIERARCHY_AGENT_ENABLED" in p.read_text(errors="ignore")
    ]
    assert hits == []
    assert "HIERARCHY_AGENT_ENABLED" not in (root / "env.example").read_text()


def test_kb21_fixed_filings_workflows_drop_their_sessions(monkeypatch):
    """KB-21 fixed (FA-3, D-77): every filings workflow deletes its ADK session
    when a run ends, so a long-lived worker's memory does not grow per filing."""
    from gotham.application.filings import company_pipeline, pipeline

    monkeypatch.setattr(
        pipeline,
        "make_guidance_extract_node",
        lambda **k: lambda s: {**s, "status": "x"},
    )
    monkeypatch.setattr(pipeline, "make_guidance_save_node", lambda **k: lambda s: s)
    runner = pipeline.build_guidance_only_graph()
    for i in range(5):
        runner.invoke({"i": i})
    assert runner.session_count() == 0
    assert pipeline.build_filing_graph(object()).session_count() == 0
    assert (
        company_pipeline.build_company_graph(quarterly_service=object()).session_count()
        == 0
    )
    from gotham.harness.orchestration.workflow import Workflow

    assert "keep_sessions" not in Workflow.__init__.__code__.co_varnames
