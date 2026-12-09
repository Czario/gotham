"""Agent-loop contract tests for BOTH harnesses (both on the ADK engine since C7).

``filings_agent.agent.loop.run_agent_loop`` (FA) and
``earnings_agents.agent.loop.run_agent_loop`` (EA) are separate forks.  Shared
behaviors run against both through the ``loop`` fixture; fork-specific behaviors
(and known differences) are pinned explicitly.  Everything uses the scripted
fake model, so no network or keys are involved.

Covered: stop conditions, retries/nudges, max iterations, tool errors, unknown
tools, invalid arguments, provider errors, cancellation, callbacks, result caps.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

import pytest
from gotham.harness.models.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from gotham.harness.tools.schema import tool

from tests.support.fake_llm import (
    ScriptedChatModel,
    finalize,
    invalid_tool_call,
    text,
    tool_call,
    tool_calls,
)


@tool
def echo(value: int) -> str:
    """Echo an integer back."""
    return f"echo:{value}"


@tool
def explode(reason: str) -> str:
    """Always raises."""
    raise ValueError(f"exploded: {reason}")


@tool
def big(n: int) -> str:
    """Return n characters."""
    return "x" * n


@tool
def read_lines(start: int, end: int) -> str:
    """Pretend document reader with the large cap."""
    return "L" * (end - start)


@tool
def interrupt() -> str:
    """Simulates Ctrl-C arriving while a tool runs."""
    raise KeyboardInterrupt


def _json_parser(s: str):
    try:
        v = json.loads(s)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


@dataclass
class Loop:
    name: str
    finalize_name: str
    run: Callable[..., Any]


@pytest.fixture(params=["filings", "earnings"])
def loop(request, monkeypatch):
    if request.param == "filings":
        from gotham.harness.loop import filings_loop as fa

        def run(llm, tools, **kw):
            return fa.run_agent_loop("SYSTEM", "START", tools, chat_llm=llm, **kw)

        return Loop("filings", "finalize_review", run)

    from gotham.harness.loop import earnings_loop as ea

    def run(llm, tools, **kw):
        monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
        kw.setdefault("parse_final_result", _json_parser)
        kw.setdefault(
            "recovery_regex",
            __import__("re").compile(r"\{.*\}", __import__("re").DOTALL),
        )
        return ea.run_agent_loop("SYSTEM", "START", tools, **kw)

    return Loop("earnings", "finalize_extraction", run)


def _tool_messages(call) -> list[ToolMessage]:
    return [m for m in call.messages if isinstance(m, ToolMessage)]


# ── stop conditions ──────────────────────────────────────────────────────────


def test_finalize_first_turn_stops(loop):
    llm = ScriptedChatModel([finalize({"a": 1}, loop.finalize_name)])
    assert loop.run(llm, []) == {"a": 1}
    assert llm.call_count == 1


def test_tool_then_finalize_feeds_result_back(loop):
    llm = ScriptedChatModel(
        [tool_call("echo", value=7), finalize({"done": True}, loop.finalize_name)]
    )
    assert loop.run(llm, [echo]) == {"done": True}
    assert [m.content for m in _tool_messages(llm.calls[1])] == ["echo:7"]


def test_finalize_tool_is_bound_after_user_tools(loop):
    llm = ScriptedChatModel([finalize({}, loop.finalize_name)])
    loop.run(llm, [echo])
    assert llm.calls[0].tool_names == ["echo", loop.finalize_name]


def test_har4_text_reply_with_json_is_nudged_to_finalize(loop):
    """HAR-4 (D-85): a plain-text answer does not end the loop; the model is
    asked to call the finalize tool, and a finalize call ends it."""
    llm = ScriptedChatModel(
        [text('Here: {"k": 2}'), finalize({"k": 3}, loop.finalize_name)]
    )
    assert loop.run(llm, []) == {"k": 3}
    assert llm.call_count == 2
    nudge = llm.calls[1].messages[-1]
    assert isinstance(nudge, HumanMessage) and loop.finalize_name in nudge.content


def test_har4_text_reply_mentioning_finalize_is_nudged(loop):
    llm = ScriptedChatModel(
        [text("I will finalize now."), finalize({"k": 1}, loop.finalize_name)]
    )
    assert loop.run(llm, []) == {"k": 1}
    assert llm.call_count == 2


def test_har4_text_json_is_still_recovered_when_the_model_never_finalizes(loop):
    llm = ScriptedChatModel([text('Here: {"k": 2}')], repeat_last=True)
    assert loop.run(llm, [], max_steps=3) == {"k": 2}


def test_har4_filings_recovered_json_must_pass_the_validator():
    from gotham.harness.loop.filings_loop import run_agent_loop

    seen = []

    def validator(parsed):
        seen.append(parsed)
        return None if parsed.get("ok") else "missing ok"

    bad = ScriptedChatModel([text('{"ok": false}')], repeat_last=True)
    assert (
        run_agent_loop("S", "M", [], chat_llm=bad, finalize_validator=validator) is None
    )
    good = ScriptedChatModel([text('{"ok": true}')], repeat_last=True)
    assert run_agent_loop(
        "S", "M", [], chat_llm=good, finalize_validator=validator
    ) == {"ok": True}
    assert seen == [{"ok": False}, {"ok": True}]


def test_har4_earnings_default_recovery_handles_nested_evidence(monkeypatch):
    from gotham.harness.loop import earnings_loop as ea

    reply = text(
        'Final: {"revenue": 1300, "__scale__": "millions", '
        '"__evidence__": {"revenue": "Revenue 1,300"}}'
    )
    llm = ScriptedChatModel([reply], repeat_last=True)
    monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
    out = ea.run_agent_loop(
        "S", "M", [], max_steps=2, parse_final_result=__import__("json").loads
    )
    assert out == {
        "revenue": 1300,
        "__scale__": "millions",
        "__evidence__": {"revenue": "Revenue 1,300"},
    }


def test_unparseable_finalize_is_reported_and_loop_continues(loop):
    llm = ScriptedChatModel(
        [
            finalize("not json", loop.finalize_name),
            finalize({"ok": 1}, loop.finalize_name),
        ]
    )
    assert loop.run(llm, []) == {"ok": 1}
    assert "Failed to parse result JSON" in _tool_messages(llm.calls[1])[0].content


# ── max iterations ───────────────────────────────────────────────────────────


def test_max_steps_caps_a_model_that_never_finalizes(loop):
    # Distinct args each turn so the FA repeat-detector does not exit early.
    llm = ScriptedChatModel([tool_call("echo", value=i) for i in range(10)])
    assert loop.run(llm, [echo], max_steps=4) is None
    assert llm.call_count == 4


def test_default_step_caps(monkeypatch):
    from gotham.infrastructure.config import earnings as ea_cfg
    from gotham.infrastructure.config import filings as fa_cfg

    assert fa_cfg.AGENT_MAX_STEPS == 8
    assert ea_cfg.AGENT_MAX_STEPS == 30


# ── retries / nudges ─────────────────────────────────────────────────────────


def test_filings_text_replies_get_nudged_then_exit_after_three():
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([text("thinking")], repeat_last=True)
    assert run_agent_loop("S", "M", [], chat_llm=llm, max_steps=8) is None
    assert llm.call_count == 3
    nudge = llm.calls[1].messages[-1]
    assert isinstance(nudge, HumanMessage) and "finalize_review" in nudge.content


def test_filings_max_retries_is_capped_at_three():
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([text("thinking")], repeat_last=True)
    run_agent_loop("S", "M", [], chat_llm=llm, max_steps=8, max_retries=10)
    assert llm.call_count == 3


def test_filings_repeated_identical_tool_calls_count_as_non_resolving():
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([tool_call("echo", value=1)], repeat_last=True)
    assert run_agent_loop("S", "M", [echo], chat_llm=llm, max_steps=8) is None
    assert llm.call_count == 4  # first call resolves; next three are repeats


def test_earnings_text_replies_are_nudged_until_step_cap(monkeypatch):
    from gotham.harness.loop import earnings_loop as ea

    llm = ScriptedChatModel([text("thinking")], repeat_last=True)
    monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
    assert ea.run_agent_loop("S", "M", [], max_steps=5) is None
    assert llm.call_count == 5  # EA has no consecutive-retry exit
    assert "get_document_info" in llm.calls[1].messages[-1].content


def test_filings_validator_rejection_is_fed_back_and_retried():
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([finalize({"n": 1}), finalize({"n": 2})])
    out = run_agent_loop(
        "S",
        "M",
        [],
        chat_llm=llm,
        finalize_validator=lambda p: None if p["n"] == 2 else "n must be 2",
    )
    assert out == {"n": 2}
    assert _tool_messages(llm.calls[1])[0].content == "Cannot finalize yet: n must be 2"


# ── tool errors ──────────────────────────────────────────────────────────────


def test_tool_exception_becomes_tool_error_message(loop):
    llm = ScriptedChatModel(
        [tool_call("explode", reason="r"), finalize({}, loop.finalize_name)]
    )
    loop.run(llm, [explode])
    assert _tool_messages(llm.calls[1])[0].content == "Tool error: exploded: r"


def test_unknown_tool_is_reported(loop):
    llm = ScriptedChatModel([tool_call("nope"), finalize({}, loop.finalize_name)])
    loop.run(llm, [])
    assert _tool_messages(llm.calls[1])[0].content == "Unknown tool: nope"


def test_schema_violation_becomes_tool_error(loop):
    llm = ScriptedChatModel(
        [tool_call("echo", value="not-an-int"), finalize({}, loop.finalize_name)]
    )
    loop.run(llm, [echo])
    msg = _tool_messages(llm.calls[1])[0].content
    assert msg.startswith("Tool error:") and "value" in msg


def test_earnings_invalid_tool_calls_get_an_error_tool_message(monkeypatch):
    from gotham.harness.loop import earnings_loop as ea

    llm = ScriptedChatModel(
        [invalid_tool_call("echo", "bad json"), finalize({}, "finalize_extraction")]
    )
    monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
    ea.run_agent_loop("S", "M", [echo], parse_final_result=_json_parser)
    assert (
        _tool_messages(llm.calls[1])[0].content
        == "Error: Invalid arguments for tool echo: bad json"
    )


def test_filings_answers_invalid_tool_calls():
    """Like EA, FA replies to a provider-side invalid call with an error.

    The call stays in the model's message, so without a reply DeepSeek and
    OpenAI reject the next request (400 "insufficient tool messages").
    """
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ScriptedChatModel([invalid_tool_call("echo"), finalize({"ok": 1})])
    assert run_agent_loop("S", "M", [echo], chat_llm=llm) == {"ok": 1}
    last = llm.calls[1].messages[-1]
    assert isinstance(last, ToolMessage)
    assert str(last.content).startswith("Error: Invalid arguments for tool echo")


def test_earnings_sanitizer_pads_missing_tool_messages():
    from gotham.harness.loop.earnings_loop import _sanitize_tool_messages

    msgs = [
        SystemMessage("s"),
        AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "a"}]),
        HumanMessage("next"),
    ]
    out = _sanitize_tool_messages(msgs)
    assert isinstance(out[2], ToolMessage) and out[2].tool_call_id == "a"


# ── provider errors / cancellation ───────────────────────────────────────────


def test_provider_error_raises_without_retry(loop):
    import importlib

    mod = importlib.import_module(
        f"gotham.harness.loop.{'filings_loop' if loop.name == 'filings' else 'earnings_loop'}"
    )
    llm = ScriptedChatModel([RuntimeError("HTTP 503 upstream")])
    with pytest.raises(mod.AgentProviderError, match="HTTP 503 upstream"):
        loop.run(llm, [])
    assert llm.call_count == 1


def test_keyboard_interrupt_from_model_propagates(loop):
    llm = ScriptedChatModel([KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        loop.run(llm, [])


def test_keyboard_interrupt_inside_tool_propagates(loop):
    llm = ScriptedChatModel([tool_call("interrupt"), finalize({}, loop.finalize_name)])
    with pytest.raises(KeyboardInterrupt):
        loop.run(llm, [interrupt])


def test_filings_diagnostic_log_handlers_are_removed_after_interrupt():
    import logging

    from gotham.harness.loop.filings_loop import run_agent_loop

    before = len(logging.getLogger("httpx").handlers)
    with pytest.raises(KeyboardInterrupt):
        run_agent_loop("S", "M", [], chat_llm=ScriptedChatModel([KeyboardInterrupt()]))
    assert len(logging.getLogger("httpx").handlers) == before


def test_no_timeout_or_cost_limit_exists_in_either_loop():
    """There is no wall-clock or token budget parameter (audit HAR-6)."""
    import inspect

    from gotham.harness.loop.earnings_loop import run_agent_loop as ea_run
    from gotham.harness.loop.filings_loop import run_agent_loop as fa_run

    for fn in (fa_run, ea_run):
        params = set(inspect.signature(fn).parameters)
        assert not params & {
            "timeout",
            "deadline",
            "max_tokens",
            "token_budget",
            "cost_limit",
        }


# ── multiple calls per turn / callbacks / events ─────────────────────────────


def test_filings_runs_finalize_after_other_tools_in_same_turn():
    from gotham.harness.loop.filings_loop import run_agent_loop

    ran = []

    @tool
    def side(x: int) -> str:
        """Record execution."""
        ran.append(x)
        return "ok"

    turn = tool_calls(
        ("finalize_review", {"result_json": '{"v": 1}'}), ("side", {"x": 1})
    )
    assert run_agent_loop("S", "M", [side], chat_llm=ScriptedChatModel([turn])) == {
        "v": 1
    }
    assert ran == [1]


def test_earnings_runs_tools_in_given_order_including_finalize():
    from gotham.harness.loop import earnings_loop as ea

    ran = []

    @tool
    def side(x: int) -> str:
        """Record execution."""
        ran.append(x)
        return "ok"

    turn = tool_calls(
        ("finalize_extraction", {"result_json": '{"v": 1}'}), ("side", {"x": 1})
    )
    import pytest as _p

    mp = _p.MonkeyPatch()
    mp.setattr(ea, "build_chat_llm", lambda: ScriptedChatModel([turn]))
    try:
        assert ea.run_agent_loop("S", "M", [side], parse_final_result=_json_parser) == {
            "v": 1
        }
    finally:
        mp.undo()
    assert ran == [1]


def test_filings_callbacks_and_event_stream():
    from gotham.harness.loop.filings_loop import run_agent_loop

    events = []
    llm = ScriptedChatModel(
        [tool_call("echo", value=1), tool_call("echo", value=2), finalize({"x": 1})]
    )
    run_agent_loop(
        "S",
        "M",
        [echo],
        chat_llm=llm,
        on_event=events.append,
        before_tool_callback=lambda name, args: (
            "blocked" if args.get("value") == 1 else None
        ),
        after_tool_callback=lambda name, args, result: result.upper(),
    )
    assert [m.content for m in _tool_messages(llm.calls[1])] == ["blocked"]
    assert [m.content for m in _tool_messages(llm.calls[2])][-1] == "ECHO:2"
    assert [e["event"] for e in events] == [
        "llm_step",
        "tool_call",
        "llm_step",
        "tool_call",
        "llm_step",
        "tool_call",
        "finalize",
    ]


# ── result size limits ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "tool_name,size,cap",
    [("big", 20_000, 8_000), ("read_lines", 100_000, 60_000)],
)
def test_tool_results_are_truncated_per_tool_cap(loop, tool_name, size, cap):
    args = {"n": size} if tool_name == "big" else {"start": 0, "end": size}
    llm = ScriptedChatModel(
        [tool_call(tool_name, **args), finalize({}, loop.finalize_name)]
    )
    loop.run(llm, [big, read_lines])
    content = _tool_messages(llm.calls[1])[0].content
    if tool_name == "read_lines":  # document text is framed after the cap (SEC-1a)
        from gotham.harness.context.untrusted import END_MARKER

        assert content.endswith(END_MARKER)
        content = content.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert content.endswith("\n... (truncated)")
    assert len(content) == cap + len("\n... (truncated)")


def test_filings_non_string_tool_results_are_not_capped():
    from gotham.harness.loop.filings_loop import run_agent_loop

    @tool
    def huge_dict() -> dict:
        """Returns a big dict."""
        return {"k": "v" * 50_000}

    llm = ScriptedChatModel([tool_call("huge_dict"), finalize({})])
    run_agent_loop("S", "M", [huge_dict], chat_llm=llm)
    assert len(_tool_messages(llm.calls[1])[0].content) > 50_000


def test_har3_context_overflow_is_typed_and_not_retryable(loop):
    """HAR-3 (D-76): a provider context-overflow error leaves the loop as
    AgentContextOverflowError (an AgentProviderError AND a ContextOverflowError),
    never retryable, with a stable "context window exceeded" text."""
    from gotham.domain.errors import (
        AgentContextOverflowError,
        AgentProviderError,
        ContextOverflowError,
    )

    llm = ScriptedChatModel(
        [ContextOverflowError("maximum context length is 131072 tokens")]
    )
    with pytest.raises(AgentContextOverflowError) as info:
        loop.run(llm, [])
    exc = info.value
    assert isinstance(exc, AgentProviderError) and isinstance(exc, ContextOverflowError)
    assert exc.retryable is False
    assert "context window exceeded" in str(exc)
    assert "maximum context length is 131072 tokens" in str(exc)
    assert llm.call_count == 1


def test_har3_other_provider_errors_keep_their_type(loop):
    from gotham.domain.errors import AgentContextOverflowError, AgentProviderError

    llm = ScriptedChatModel([RuntimeError("HTTP 503 upstream")])
    with pytest.raises(AgentProviderError) as info:
        loop.run(llm, [])
    assert not isinstance(info.value, AgentContextOverflowError)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("no json here", None),
        ('{broken then {"a": 1}', '{"a": 1}'),
        ('{"a": 1} and later {"b": {"c": 2}}', '{"b": {"c": 2}}'),
        ("only {", None),
    ],
)
def test_har4_last_json_object(reply, expected):
    from gotham.harness.models.llm_json import LastJsonObject

    match = LastJsonObject().search(reply)
    assert (match.group() if match else None) == expected
