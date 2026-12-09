"""Edge paths of the agent loops on ADK (C7): setup failures, callbacks,
diagnostics, the earnings result parser, and the engine's interrupt path."""

from __future__ import annotations

import logging
import re

import pytest
from gotham.harness.models.messages import AIMessage
from gotham.harness.tools.schema import tool

from gotham.harness.tracing import hooks
from tests.support.fake_llm import ScriptedChatModel, finalize, text, tool_call
from tests.support.golden import assert_golden_json


@tool
def search(query: str) -> str:
    """Search the document."""
    return f"hit for {query}"


@tool
def propose_hierarchy(tree: str) -> str:
    """Propose a tree."""
    return "Saved"


@pytest.fixture
def progress():
    calls: list[str] = []
    details: list[str] = []
    hooks.set_call_callback(calls.append)
    hooks.set_detail_callback(details.append)
    yield calls, details
    hooks.set_call_callback(None)
    hooks.set_detail_callback(None)


# ── filings ──────────────────────────────────────────────────────────────────


def test_filings_fails_loudly_when_no_model_can_be_built(monkeypatch):
    """HAR-16 (D-93): no model is a ConfigError, not a silent "no result"."""
    import pytest

    from gotham.domain.errors import ConfigError
    from gotham.harness.loop import filings_loop

    def broken(role=None):
        raise ValueError("no provider configured")

    monkeypatch.setattr(filings_loop, "build_chat_llm", broken)
    with pytest.raises(
        ConfigError, match="agent loop unavailable for AAPL: no provider"
    ):
        filings_loop.run_agent_loop("S", "M", [search], ticker="AAPL")


def test_filings_after_tool_callback_replaces_the_result():
    from gotham.harness.loop import filings_loop

    llm = ScriptedChatModel([tool_call("search", "c1", query="q"), finalize({"a": 1})])
    out = filings_loop.run_agent_loop(
        "S",
        "M",
        [search],
        chat_llm=llm,
        after_tool_callback=lambda name, args, result: f"checked: {result}",
    )
    assert out == {"a": 1}
    from gotham.harness.context.untrusted import frame_untrusted

    # the callback's result is what is framed (SEC-1a)
    assert llm.calls[1].messages[-1].content == frame_untrusted(
        "checked: hit for q", source="search"
    )


def test_filings_hierarchy_tool_past_retry_limit_ends_the_run():
    from gotham.harness.loop import filings_loop

    llm = ScriptedChatModel(
        [
            tool_call("propose_hierarchy", "p1", tree="a"),
            tool_call("propose_hierarchy", "p2", tree="b"),
            finalize({"a": 1}),
        ]
    )
    out = filings_loop.run_agent_loop(
        "S", "M", [propose_hierarchy], chat_llm=llm, max_retries=1, max_steps=5
    )
    # second propose exceeds max_retries=1 -> non-resolving step -> exit
    assert out is None and len(llm.calls) == 2


def test_filings_second_finalize_in_one_turn_is_ignored():
    from gotham.harness.loop import filings_loop

    events: list[dict] = []
    llm = ScriptedChatModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "finalize_review",
                        "args": {"result_json": '{"a": 1}'},
                        "id": "f1",
                    },
                    {
                        "name": "finalize_review",
                        "args": {"result_json": '{"b": 2}'},
                        "id": "f2",
                    },
                ],
            )
        ]
    )
    out = filings_loop.run_agent_loop(
        "S", "M", [], chat_llm=llm, on_event=events.append
    )
    assert out == {"a": 1}
    assert [e["event"] for e in events].count("finalize") == 1


def test_filings_failing_event_sink_does_not_break_the_run():
    from gotham.harness.loop import filings_loop

    def sink(_record):
        raise RuntimeError("sink down")

    llm = ScriptedChatModel([finalize({"a": 1})])
    assert filings_loop.run_agent_loop("S", "M", [], chat_llm=llm, on_event=sink) == {
        "a": 1
    }


def test_filings_finalize_tool_returns_its_payload():
    from gotham.harness.loop.filings_loop import _build_finalize_tool

    t = _build_finalize_tool("finalize_review", "Finish.")
    assert t.name == "finalize_review"
    assert t.invoke({"result_json": '{"a": 1}'}) == '{"a": 1}'


def test_network_diagnostics_are_reported(progress):
    from gotham.harness.loop.filings_loop import _NetworkDiagnosticHandler

    calls, details = progress
    handler = _NetworkDiagnosticHandler()

    def emit(msg, *args):
        handler.emit(logging.LogRecord("openai", logging.INFO, "", 0, msg, args, None))

    emit("Retrying request in 0.5 seconds")
    emit("Request timed out")
    emit("unrelated")
    emit("bad %d format", "x")  # getMessage raises; swallowed
    assert calls == [
        "  [network]  ⚠ API connection issue, retrying request in 0.5 seconds",
        "  [network]  ⚠ connection delay/timeout: Request timed out",
    ]
    assert details == ["⚠ retrying API connection...", "⚠ connection timeout..."]


def test_tool_exception_inside_a_policy_callback_propagates():
    from gotham.harness.loop import filings_loop

    def broken(name, args):
        raise LookupError("callback bug")

    llm = ScriptedChatModel([tool_call("search", "c1", query="q"), finalize({"a": 1})])
    with pytest.raises(LookupError, match="callback bug"):
        filings_loop.run_agent_loop(
            "S", "M", [search], chat_llm=llm, before_tool_callback=broken
        )


# ── earnings ─────────────────────────────────────────────────────────────────


def _earnings(monkeypatch, llm, **kw):
    from gotham.harness.loop import earnings_loop

    monkeypatch.setattr(earnings_loop, "build_chat_llm", lambda: llm)
    return earnings_loop.run_agent_loop("S", "M", [search], **kw)


def test_earnings_fails_loudly_when_no_model_can_be_built(monkeypatch):
    """HAR-16 (D-93)."""
    import pytest

    from gotham.domain.errors import ConfigError
    from gotham.harness.loop import earnings_loop

    def broken():
        raise ValueError("no provider configured")

    monkeypatch.setattr(earnings_loop, "build_chat_llm", broken)
    with pytest.raises(ConfigError, match="agent loop unavailable for AAPL"):
        earnings_loop.run_agent_loop("S", "M", [search], ticker="AAPL")


def test_earnings_long_tool_args_are_shortened_in_progress(monkeypatch, progress):
    calls, _ = progress
    llm = ScriptedChatModel(
        [
            tool_call("search", "c1", query="q" * 200),
            finalize({"a": 1}, "finalize_extraction"),
        ]
    )
    _earnings(monkeypatch, llm, parse_final_result=lambda s: {"ok": s})
    line = next(c for c in calls if "→ search(" in c)
    brief = ("query=" + repr("q" * 200))[:110] + "…"
    assert line == f"  [tool]  step 1 → search({brief})"


def test_earnings_finalize_accepts_an_object_payload(monkeypatch):
    llm = ScriptedChatModel(
        [tool_call("finalize_extraction", "f1", result_json={"Revenue": 5})]
    )
    seen: list[str] = []
    out = _earnings(
        monkeypatch, llm, parse_final_result=lambda s: seen.append(s) or {"r": 1}
    )
    assert out == {"r": 1} and seen == ['{"Revenue": 5}']


def test_earnings_recovery_skips_unparseable_matches(monkeypatch):
    llm = ScriptedChatModel([text('done {"bad"}')], repeat_last=True)
    out = _earnings(
        monkeypatch,
        llm,
        parse_final_result=lambda s: None,
        recovery_regex=re.compile(r"\{.*\}"),
        max_steps=2,
    )
    assert out is None


def test_earnings_finalize_tool_returns_its_payload():
    from gotham.harness.loop.earnings_loop import _build_finalize_tool

    t = _build_finalize_tool("finalize_extraction", "Finish.")
    assert t.invoke({"result_json": "{}"}) == "{}"


_PARSER_INPUTS = {
    "text_before_json": 'Result: {"Revenue": "1,234"}',
    "fenced": '```json\n{"Revenue": 10, "__scale__": "millions"}\n```',
    "not_json": "{not json}",
    "evidence_as_string": '{"Revenue": 2, "__evidence__": "{\\"Revenue\\": {\\"scale\\": \\"thousands\\", \\"lines\\": [3, 4]}}"}',
    "evidence_bad_string": '{"Revenue": 2, "__evidence__": "{oops"}',
    "nearby_scale": (
        '{"Revenue": 2, "Cost": 3, "__evidence__": {'
        '"Revenue": {"lines": [10, 12]}, '
        '"Cost": {"lines": [11, 13], "scale": "millions"}, '
        '"Odd": {"lines": ["a", "b"], "scale": "millions"}, '
        '"Short": {"lines": [1], "scale": "millions"}, '
        '"Text": "not a dict"}}'
    ),
    "nearby_bad_lines": '{"Revenue": 2, "__evidence__": {"Revenue": {"lines": ["x", 1]}, "Cost": {"lines": [1, 2], "scale": "thousands"}}}',
    "booleans_and_text": '{"__company_mismatch__": true, "Note": "n/a", "Revenue": "(175,685)", "__scale__": "thousands"}',
    "shares": '{"Weighted average shares outstanding": 15, "EPS": 1.5, "__scale__": "millions"}',
    "gross_margin_dollars": '{"Gross margin": 500, "__scale__": "thousands"}',
}


def test_earnings_result_parser_outputs():
    from gotham.harness.loop.earnings_loop import _parse_llm_response

    out = {
        name: _parse_llm_response(raw, 1, 1, {"EPS"})
        for name, raw in _PARSER_INPUTS.items()
    }
    out["shares_hint"] = _parse_llm_response(_PARSER_INPUTS["shares"], 1000, 1, set())
    out["prescan_dollars"] = _parse_llm_response('{"Revenue": 7}', 1, 1000, set())
    assert_golden_json("loop/earnings_result_parser.json", out)


# ── engine ───────────────────────────────────────────────────────────────────


def test_base_policy_requires_the_loop_decisions():
    from gotham.harness.loop.policies import LoopPolicy, LoopState

    p, s = LoopPolicy(), LoopState()
    for call in (
        p.finalize_tool,
        lambda: p.call_model(s, None, []),
        lambda: p.run_tool_call(s, {}),
        lambda: p.invalid_call_reply(s, {}),
        lambda: p.on_text_reply(s, None),
    ):
        with pytest.raises(NotImplementedError):
            call()
    assert p.order_tool_calls([{"name": "a"}]) == [{"name": "a"}]
    assert p.invalid_tool_calls(None) == []
    assert p.prepare_messages(s, ["m"]) == ["m"]
    assert p.end_tool_step(s) is False
    assert p.on_step_cap(s) is None
    s.final_result = {"a": 1}
    assert p.finish(s) == {"a": 1}

    class Bindable:
        def bind_tools(self, tools):
            return ("bound", tools)

    assert p.bind_tools(Bindable(), ["t"]) == ("bound", ["t"])


def test_interrupt_on_the_caller_thread_unwinds_the_adk_thread(monkeypatch):
    import threading

    from gotham.harness import adk_runtime
    from gotham.harness.loop import filings_loop

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(adk_runtime.CallerThread, "serve", interrupted)
    before = {t.ident for t in threading.enumerate()}
    with pytest.raises(KeyboardInterrupt):
        filings_loop.run_agent_loop(
            "S", "M", [], chat_llm=ScriptedChatModel([finalize({"a": 1})])
        )
    for t in threading.enumerate():
        if t.name == "gotham-adk" and t.ident not in before:
            t.join(timeout=5)
            assert not t.is_alive()


def test_earnings_invalid_call_in_the_finalizing_turn_still_gets_its_reply(monkeypatch):
    from gotham.harness.models.messages import AIMessage

    from gotham.harness.loop import earnings_loop

    turn = AIMessage(
        content="",
        tool_calls=[
            {"name": "finalize_extraction", "args": {"result_json": "{}"}, "id": "f1"}
        ],
        invalid_tool_calls=[
            {"name": "search", "args": "{bad", "id": "i1", "error": "bad json"}
        ],
    )
    llm = ScriptedChatModel([turn])
    monkeypatch.setattr(earnings_loop, "build_chat_llm", lambda: llm)
    calls: list[str] = []
    hooks.set_call_callback(calls.append)
    try:
        out = earnings_loop.run_agent_loop(
            "S", "M", [search], parse_final_result=lambda s: {"done": True}
        )
    finally:
        hooks.set_call_callback(None)
    assert out == {"done": True} and len(llm.calls) == 1
    assert "  [tool]  ✗ invalid call to search: bad json" in calls


def test_filings_answers_every_invalid_tool_call(monkeypatch):
    """A malformed tool call gets a reply too (hierarchy agent, PLTR).

    The model sent a valid call and one whose arguments did not parse; only
    the valid one got a tool message, so DeepSeek rejected the next request
    with 400 "insufficient tool messages following tool_calls message".
    """
    from gotham.harness.loop import filings_loop
    from gotham.harness.models.messages import ToolMessage

    turn = AIMessage(
        content="",
        tool_calls=[{"name": "search", "args": {"query": "x"}, "id": "v1"}],
        invalid_tool_calls=[
            {
                "name": "propose_hierarchy",
                "args": "{bad",
                "id": "i1",
                "error": "bad json",
            }
        ],
    )
    llm = ScriptedChatModel([turn, finalize({"a": 1})])
    calls: list[str] = []
    hooks.set_call_callback(calls.append)
    try:
        out = filings_loop.run_agent_loop(
            "S", "M", [search, propose_hierarchy], chat_llm=llm, ticker="PLTR"
        )
    finally:
        hooks.set_call_callback(None)
    assert out == {"a": 1}
    replies = {
        m.tool_call_id: str(m.content)
        for m in llm.calls[1].messages
        if isinstance(m, ToolMessage)
    }
    assert set(replies) == {"v1", "i1"}
    assert replies["i1"].startswith(
        "Error: Invalid arguments for tool propose_hierarchy: bad json"
    )
    assert "  [tool]  ✗ invalid call to propose_hierarchy: bad json" in calls


def test_filings_loop_says_when_an_llm_call_is_still_waiting(monkeypatch):
    """A stalled DeepSeek request left no log line for minutes (D-165)."""
    import threading

    import gotham.harness.loop.filings_loop as fl
    from gotham.harness.tracing.hooks import set_call_callback

    class _S:
        LLM_PROVIDER = "deepseek"
        LLM_WAIT_LOG_SECONDS = 0.02

    monkeypatch.setattr(fl, "_settings", lambda: _S())
    policy = fl.FilingsLoopPolicy(
        ticker="PLTR",
        max_retries=1,
        finalize_name="finalize_hierarchy",
        finalize_description=None,
        parse_final_result=lambda _: None,
        recovery_regex=fl.re.compile("x"),
        on_event=None,
        before_tool_callback=None,
        after_tool_callback=None,
        finalize_validator=None,
        task_label="income hierarchy",
    )
    lines: list[str] = []
    set_call_callback(lines.append)
    try:
        with policy._waiting_log(1, "deepseek"):
            threading.Event().wait(0.1)
    finally:
        set_call_callback(None)
    assert lines, "no waiting line while the call was open"
    assert lines[0].startswith(
        "  [wait]  PLTR income hierarchy: still waiting on deepseek ("
    )
    seen = len(lines)
    threading.Event().wait(0.06)
    assert len(lines) == seen, "kept logging after the call returned"
