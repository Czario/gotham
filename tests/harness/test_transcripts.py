"""OBS-2 (D-81): one replayable transcript per agent loop run."""

from __future__ import annotations

import hashlib
import re

import pytest

from gotham.domain.errors import AgentProviderError
from gotham.harness.tools.schema import tool
from gotham.harness.tracing import transcripts, usage
from tests.support.fake_llm import ScriptedChatModel, finalize, text, tool_call


@tool
def echo(value: int) -> str:
    """Echo an integer back."""
    return f"echo:{value}"


def _filings(llm, **kw):
    from gotham.harness.loop import filings_loop as fa

    return fa.run_agent_loop(
        "SYSTEM PROMPT", "START", [echo], chat_llm=llm, ticker="AAPL", **kw
    )


def _earnings(llm, monkeypatch):
    from gotham.harness.loop import earnings_loop as ea

    monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
    return ea.run_agent_loop(
        "SYSTEM PROMPT",
        "START",
        [echo],
        ticker="MSFT",
        parse_final_result=lambda s: {"ok": s},
        recovery_regex=re.compile(r"\{.*\}", re.S),
    )


@pytest.fixture
def got():
    out: list[transcripts.TranscriptRecord] = []
    remove = transcripts.add_transcript_sink(out.append)
    yield out
    remove()


def test_filings_run_is_recorded_with_tool_io_and_usage(got):
    llm = ScriptedChatModel([tool_call("echo", value=7), finalize({"a": 1})])
    with usage.run_context("run-9"):
        assert _filings(llm) == {"a": 1}
    (t,) = got
    assert t.run_id == "run-9" and t.agent == "finalize_review" and t.ticker == "AAPL"
    assert t.prompt_hash == hashlib.sha256(b"SYSTEM PROMPT").hexdigest()
    assert t.outcome == "finalized" and t.result == {"a": 1} and t.steps == 2
    assert [m["type"] for m in t.messages][:3] == ["system", "human", "ai"]
    assert t.messages[2]["tool_calls"][0]["name"] == "echo"
    assert [(io["name"], io["args"], io["result"]) for io in t.tool_io][0] == (
        "echo",
        {"value": 7},
        "echo:7",
    )
    assert [u["step"] for u in t.usage] == [1, 2]
    doc = t.to_doc()
    assert doc["run_id"] == "run-9" and doc["truncated"] is False


def test_earnings_run_without_result_is_recorded(got, monkeypatch):
    llm = ScriptedChatModel([text("no json here")], repeat_last=True)
    assert _earnings(llm, monkeypatch) is None
    (t,) = got
    assert t.ticker == "MSFT" and t.outcome == "no_result" and t.result is None


def test_provider_error_is_recorded_then_raised(got):
    with pytest.raises(AgentProviderError):
        _filings(ScriptedChatModel([RuntimeError("HTTP 503 upstream")]))
    (t,) = got
    assert t.outcome == "error" and "HTTP 503 upstream" in t.error


def test_long_messages_are_capped_and_flagged(got, monkeypatch):
    monkeypatch.setattr(transcripts, "MAX_CONTENT_CHARS", 10)
    _filings(ScriptedChatModel([tool_call("echo", value=1), finalize({"a": 1})]))
    (t,) = got
    assert t.truncated is True
    assert all(
        len(str(m["content"])) <= 10 + len(transcripts.TRUNCATED) for m in t.messages
    )


def test_a_broken_transcript_never_breaks_the_run(monkeypatch, caplog):
    def boom(**_kw):
        raise RuntimeError("cannot build")

    monkeypatch.setattr(transcripts, "build_record", boom)
    assert _filings(ScriptedChatModel([finalize({"a": 1})])) == {"a": 1}
    assert "transcript not recorded: cannot build" in caplog.text


def test_model_name_falls_back_to_the_configured_model(got):
    from gotham.harness.loop.agent import _model_name

    class _Named(ScriptedChatModel):
        model_name = "llama-3.3"

    assert _model_name(_Named([])) == "llama-3.3"
    assert _model_name(object()) is None
    _filings(_Named([finalize({"a": 1})]))
    assert got[0].model == "llama-3.3"
