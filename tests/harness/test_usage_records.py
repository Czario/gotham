"""OBS-1 (D-80): one UsageRecord per model call, on both agent loops."""

from __future__ import annotations

import re

import pytest

from gotham.harness.models.messages import AIMessage
from gotham.harness.tracing import usage
from tests.support.fake_llm import ScriptedChatModel, finalize, tool_call
from gotham.harness.tools.schema import tool


@tool
def echo(value: int) -> str:
    """Echo an integer back."""
    return f"echo:{value}"


def _with_usage(msg: AIMessage, inp: int, out: int, cached: int | None = None):
    details = {"cache_read": cached} if cached is not None else {}
    msg.usage_metadata = {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": inp + out,
        "input_token_details": details,
    }
    msg.response_metadata = {"model_name": "deepseek-chat"}
    return msg


def _run(name: str, llm, monkeypatch):
    if name == "filings":
        from gotham.harness.loop import filings_loop as fa

        return fa.run_agent_loop("S", "START", [echo], chat_llm=llm, ticker="AAPL")
    from gotham.harness.loop import earnings_loop as ea

    monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
    return ea.run_agent_loop(
        "S",
        "START",
        [echo],
        ticker="AAPL",
        parse_final_result=lambda s: {"ok": s},
        recovery_regex=re.compile(r"\{.*\}", re.S),
    )


@pytest.fixture
def records():
    got: list[usage.UsageRecord] = []
    remove = usage.add_usage_sink(got.append)
    yield got
    remove()


@pytest.mark.parametrize(
    ("loop", "fin"),
    [("filings", "finalize_review"), ("earnings", "finalize_extraction")],
)
def test_one_record_per_model_call(loop, fin, records, monkeypatch):
    llm = ScriptedChatModel(
        [
            _with_usage(tool_call("echo", value=1), 1200, 40, cached=1000),
            _with_usage(finalize({"a": 1}, name=fin), 1300, 20),
        ]
    )
    with usage.run_context("run-123"):
        _run(loop, llm, monkeypatch)
    assert [r.step for r in records] == [1, 2]
    first, second = records
    assert first.run_id == "run-123" and first.agent == fin and first.ticker == "AAPL"
    assert first.model == "deepseek-chat" and first.ok is True and first.error is None
    assert (first.input_tokens, first.output_tokens, first.cached_tokens) == (
        1200,
        40,
        1000,
    )
    assert second.cached_tokens == 0
    assert first.latency_ms >= 0
    doc = first.to_doc()
    assert doc["run_id"] == "run-123" and doc["input_tokens"] == 1200 and "ts" in doc


@pytest.mark.parametrize("loop", ["filings", "earnings"])
def test_a_failed_call_is_recorded(loop, records, monkeypatch):
    llm = ScriptedChatModel([RuntimeError("HTTP 503 upstream")])
    from gotham.domain.errors import AgentProviderError

    with pytest.raises(AgentProviderError):
        _run(loop, llm, monkeypatch)
    assert len(records) == 1
    rec = records[0]
    assert rec.ok is False and "HTTP 503 upstream" in (rec.error or "")
    assert rec.input_tokens is None and rec.run_id is None


def test_missing_usage_is_recorded_as_unknown(records, monkeypatch):
    llm = ScriptedChatModel([finalize({"a": 1})])
    _run("filings", llm, monkeypatch)
    rec = records[0]
    assert rec.input_tokens is None and rec.output_tokens is None and rec.ok


def test_a_broken_sink_never_breaks_the_run(monkeypatch, caplog):
    def broken(_rec):
        raise RuntimeError("sink down")

    remove = usage.add_usage_sink(broken)
    try:
        out = _run("filings", ScriptedChatModel([finalize({"a": 1})]), monkeypatch)
    finally:
        remove()
    assert out == {"a": 1}
    assert "sink down" in caplog.text


def test_run_context_nests_and_restores():
    assert usage.current_run_id() is None
    with usage.run_context("outer"):
        with usage.run_context("inner"):
            assert usage.current_run_id() == "inner"
        assert usage.current_run_id() == "outer"
    assert usage.current_run_id() is None


def test_workflow_runs_carry_a_run_id(records):
    from gotham.harness.orchestration.workflow import END, ReplaceState, Step, Workflow

    seen = []

    def step(state):
        seen.append(usage.current_run_id())
        return state

    wf = Workflow(
        "wf",
        [Step("a", step)],
        entry="a",
        routes={"a": END},
        state=ReplaceState(),
        app_name="t",
    )
    wf.invoke({"run_id": "given"})
    wf.invoke({})
    assert seen[0] == "given"
    assert seen[1] and re.fullmatch(r"[0-9a-f]{32}", seen[1])
    with usage.run_context("outer"):
        wf.invoke({})
    assert seen[2] == "outer"  # a workflow inside a run keeps the run's id
