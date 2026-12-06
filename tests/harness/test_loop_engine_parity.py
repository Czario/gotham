"""Both agent loops behave on ADK exactly as the legacy loops did (C7).

Each scenario runs with the scripted model and is compared with the outcome
the legacy loops produced, recorded in ``tests/golden/loop/`` (C7b, while
both engines ran side by side) before they were deleted: every message sent
to the model on every call, the bound tool names, the progress lines
(``report_call``/``report_detail``), the audit events (filings ``on_event``),
tool side effects, the result, and any exception.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from gotham.harness.models.messages import AIMessage
from gotham.harness.tools.schema import tool

from gotham.harness.tracing import hooks
from tests.support.golden import assert_golden_json
from tests.support.fake_llm import (
    ScriptedChatModel,
    finalize,
    invalid_tool_call,
    text,
    tool_call,
    tool_calls,
)

SIDE_EFFECTS: list[str] = []


@tool
def search(query: str) -> str:
    """Search the document."""
    SIDE_EFFECTS.append(f"search:{query}")
    return "No lines found" if query == "none" else f"hit for {query}"


@tool
def read_lines(start: int, end: int) -> str:
    """Read lines."""
    SIDE_EFFECTS.append(f"read:{start}-{end}")
    return "L" * (end - start)


@tool
def explode(reason: str) -> str:
    """Always raises."""
    raise ValueError(f"exploded: {reason}")


@tool
def propose_hierarchy(tree: str) -> str:
    """Propose a tree."""
    SIDE_EFFECTS.append("propose")
    return "Saved\nFINDINGS: 1 issue"


TOOLS = [search, read_lines, explode, propose_hierarchy]


def _json_parser(s: str):
    try:
        v = json.loads(s)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _call(name: str, _id: str, **args: Any) -> AIMessage:
    return tool_call(name, _id, **args)


SCENARIOS: dict[str, dict[str, Any]] = {
    "finalize_first": {"script": lambda f: [finalize({"a": 1}, f)]},
    "tool_then_finalize": {
        "script": lambda f: [_call("search", "c1", query="rev"), finalize({"a": 1}, f)]
    },
    "two_tools_and_finalize_one_turn": {
        "script": lambda f: [
            AIMessage(
                content="thinking",
                tool_calls=[
                    {"name": f, "args": {"result_json": '{"x": 2}'}, "id": "f1"},
                    {"name": "search", "args": {"query": "a"}, "id": "s1"},
                    {"name": "read_lines", "args": {"start": 1, "end": 4}, "id": "r1"},
                ],
            )
        ]
    },
    "unparseable_then_good_finalize": {
        "script": lambda f: [
            tool_call(f, "f1", result_json="not json"),
            finalize({"ok": True}, f),
        ]
    },
    "text_nudges_until_exit_or_cap": {
        "script": lambda f: [text("hmm"), text("still thinking"), text("no idea")],
        "repeat_last": True,
        "max_steps": 4,
    },
    # HAR-4 (D-85): a text answer is nudged to the finalize call (golden updated)
    "text_with_json_is_recovered": {
        "script": lambda f: [text('done: {"r": 5}'), finalize({"r": 5}, f)]
    },
    "text_mentions_finalize": {
        "script": lambda f: [text("I will finalize now"), finalize({"r": 6}, f)]
    },
    "unknown_and_failing_tools": {
        "script": lambda f: [
            tool_calls(("nope", {"x": 1}), ("explode", {"reason": "r"})),
            finalize({"a": 1}, f),
        ]
    },
    "invalid_tool_call": {
        "script": lambda f: [invalid_tool_call("search"), finalize({"a": 1}, f)]
    },
    "repeated_identical_calls": {
        "script": lambda f: [
            _call("search", "c1", query="none"),
            _call("search", "c2", query="none"),
            _call("search", "c3", query="none"),
            _call("search", "c4", query="none"),
            finalize({"a": 1}, f),
        ],
        "max_steps": 8,
    },
    "hierarchy_findings_repeat": {
        "script": lambda f: [
            _call("propose_hierarchy", "p1", tree="a"),
            _call("propose_hierarchy", "p2", tree="b"),
            _call("propose_hierarchy", "p3", tree="c"),
            _call("propose_hierarchy", "p4", tree="d"),
            finalize({"a": 1}, f),
        ],
        "max_steps": 8,
    },
    "step_cap_with_tools": {
        "script": lambda f: [_call("search", "c1", query="x")],
        "repeat_last": True,
        "max_steps": 3,
    },
    "big_result_capped": {
        "script": lambda f: [
            _call("read_lines", "r1", start=0, end=70_000),
            finalize({"a": 1}, f),
        ]
    },
    "provider_error": {"script": lambda f: [RuntimeError("HTTP 402 balance")]},
    "provider_error_after_tool": {
        "script": lambda f: [_call("search", "c1", query="q"), RuntimeError("boom")]
    },
    "empty_reply_then_finalize": {
        "script": lambda f: [text(""), finalize({"a": 1}, f)]
    },
}


def _messages(call) -> list[dict]:
    out = []
    for m in call.messages:
        out.append(
            {
                "type": type(m).__name__,
                "content": m.content,
                "tool_calls": getattr(m, "tool_calls", None),
                "invalid_tool_calls": getattr(m, "invalid_tool_calls", None),
                "tool_call_id": getattr(m, "tool_call_id", None),
            }
        )
    return out


def _normalize_ids(calls: list) -> list:
    """fake_llm numbers generated call ids from a global counter; compare the
    ids by order of first appearance instead of their absolute value."""
    seen: dict[str, str] = {}

    def norm(v):
        if isinstance(v, dict):
            return {
                k: (
                    seen.setdefault(x, f"id{len(seen)}")
                    if k in ("id", "tool_call_id") and isinstance(x, str) and x
                    else norm(x)
                )
                for k, x in v.items()
            }
        if isinstance(v, list):
            return [norm(x) for x in v]
        return v

    return norm(calls)


def _run(loop_name: str, scenario: dict, monkeypatch) -> dict:
    from gotham.harness.loop import earnings_loop, filings_loop

    SIDE_EFFECTS.clear()
    calls_seen: list[str] = []
    details: list[str] = []
    events: list[dict] = []
    hooks.set_call_callback(calls_seen.append)
    hooks.set_detail_callback(details.append)
    fin = "finalize_review" if loop_name == "filings" else "finalize_extraction"
    llm = ScriptedChatModel(
        scenario["script"](fin), repeat_last=scenario.get("repeat_last", False)
    )
    kw: dict[str, Any] = {"max_steps": scenario.get("max_steps", 6)}
    outcome: dict[str, Any] = {}
    try:
        if loop_name == "filings":
            kw["on_event"] = events.append
            kw["max_retries"] = 3
            result = filings_loop.run_agent_loop(
                "SYSTEM {x}", "START", list(TOOLS), chat_llm=llm, **kw
            )
        else:
            monkeypatch.setattr(earnings_loop, "build_chat_llm", lambda: llm)
            result = earnings_loop.run_agent_loop(
                "SYSTEM {x}",
                "START",
                list(TOOLS),
                parse_final_result=_json_parser,
                recovery_regex=re.compile(r"\{.*\}", re.DOTALL),
                **kw,
            )
        outcome["result"] = result
    except Exception as exc:  # noqa: BLE001 — compared across engines
        outcome["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        hooks.set_call_callback(None)
        hooks.set_detail_callback(None)
    outcome.update(
        calls=_normalize_ids([_messages(c) for c in llm.calls]),
        tool_names=[c.tool_names for c in llm.calls],
        report_call=[re.sub(r"\d+\.\d+s", "<t>s", c) for c in calls_seen],
        report_detail=details,
        events=events,
        side_effects=list(SIDE_EFFECTS),
    )
    return outcome


@pytest.mark.parametrize("loop_name", ["filings", "earnings"])
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_adk_engine_matches_the_legacy_loops(loop_name, name, monkeypatch):
    outcome = _run(loop_name, SCENARIOS[name], monkeypatch)
    assert_golden_json(f"loop/{loop_name}_{name}.json", outcome)


def test_adk_engine_adds_no_log_noise(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    _run("earnings", SCENARIOS["tool_then_finalize"], monkeypatch)
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("google_adk") and r.levelno >= logging.WARNING
    ]


def test_adk_engine_reports_provider_token_usage():
    from gotham.harness.models.messages import AIMessage

    from gotham.harness.loop.agent import _usage

    msg = AIMessage(
        content="x",
        usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    )
    u = _usage(msg)
    assert (u.prompt_token_count, u.candidates_token_count, u.total_token_count) == (
        3,
        2,
        5,
    )
    assert _usage(AIMessage(content="x")) is None


def test_adk_engine_runs_gotham_code_on_the_caller_thread(monkeypatch):
    """Model calls, tools and progress hooks run where the legacy loop ran them,
    even when the thread already has an asyncio loop marked running (as
    Playwright's sync API leaves it)."""
    import asyncio
    import threading

    from gotham.harness.loop import filings_loop

    caller = threading.get_ident()
    seen: list[int] = []

    @tool
    def where(x: str) -> str:
        """Records the thread."""
        seen.append(threading.get_ident())
        return "ok"

    class Model(ScriptedChatModel):
        def invoke(self, messages, *a, **k):
            seen.append(threading.get_ident())
            return super().invoke(messages, *a, **k)

    marker = asyncio.new_event_loop()
    asyncio._set_running_loop(marker)  # what Playwright's greenlet leaves behind
    try:
        result = filings_loop.run_agent_loop(
            "S",
            "M",
            [where],
            chat_llm=Model([tool_call("where", "w1", x="1"), finalize({"a": 1})]),
            max_steps=4,
        )
    finally:
        asyncio._set_running_loop(None)
        marker.close()
    assert result == {"a": 1}
    assert seen and set(seen) == {caller}


def test_adk_helper_thread_unwinds_when_the_caller_is_interrupted():
    import asyncio
    import threading

    from gotham.harness.adk_runtime import CallerThread as _CallerThread

    bridge = _CallerThread()
    outcome: list[str] = []

    def adk_side():
        async def go():
            try:
                await bridge.call(lambda: "never runs")
            except asyncio.CancelledError:
                outcome.append("cancelled")

        asyncio.run(go())

    t = threading.Thread(target=adk_side)
    t.start()
    while bridge._queue.empty():
        pass
    bridge.abandon()  # what run_loop does when serve() is interrupted
    t.join(timeout=5)
    assert not t.is_alive() and outcome == ["cancelled"]
