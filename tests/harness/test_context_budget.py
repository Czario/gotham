"""HAR-1 (D-83): token estimate, budget and deterministic compaction."""

from __future__ import annotations

import re

import pytest

from gotham.domain.errors import AgentContextOverflowError, ContextOverflowError
from gotham.harness.context import budget, compaction
from gotham.harness.models.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from gotham.harness.tools.schema import tool
from tests.support.fake_llm import ScriptedChatModel, finalize, tool_call


def _round(i, size):
    call_id = f"c{i}"
    return [
        AIMessage(
            content="", tool_calls=[{"name": "big", "args": {"n": i}, "id": call_id}]
        ),
        ToolMessage(content="x" * size, tool_call_id=call_id),
    ]


def _history(sizes):
    msgs = [SystemMessage("SYSTEM"), HumanMessage("START")]
    for i, size in enumerate(sizes):
        msgs += _round(i, size)
    return msgs


def test_estimate_grows_with_text_and_tool_args():
    small = budget.estimate_tokens([HumanMessage("abc")])
    big = budget.estimate_tokens([HumanMessage("a" * 3500)])
    assert big - small == pytest.approx(1000, abs=2)
    with_args = budget.estimate_tokens(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "t", "args": {"q": "y" * 350}, "id": "1"}],
            )
        ]
    )
    assert with_args > 100


def test_under_budget_is_unchanged():
    msgs = _history([1000, 1000])
    out, removed = compaction.compact(msgs, max_tokens=10_000)
    assert out is msgs and removed == 0


def test_consumed_tool_results_become_stubs_oldest_first():
    msgs = _history([7000, 7000, 7000])  # ~6k tokens
    out, removed = compaction.compact(msgs, max_tokens=4500)
    tool_msgs = [m for m in out if isinstance(m, ToolMessage)]
    assert removed == 1
    assert tool_msgs[0].content.startswith(compaction.STUB_PREFIX)
    assert "7000 chars" in tool_msgs[0].content
    assert tool_msgs[1].content == "x" * 7000  # newer consumed result kept
    assert tool_msgs[2].content == "x" * 7000  # latest round never touched
    assert tool_msgs[0].tool_call_id == "c0"  # ids keep the pairing valid
    assert budget.estimate_tokens(out) <= 4500
    assert msgs[3].content == "x" * 7000  # the input list is not mutated
    assert compaction.compact(out, max_tokens=4500)[1] == 0  # deterministic, idempotent


def test_still_over_budget_raises_context_overflow():
    msgs = _history([7000, 70_000])  # the latest round alone is too big
    with pytest.raises(ContextOverflowError, match="context window exceeded"):
        compaction.compact(msgs, max_tokens=5000)


@tool
def big(n: int) -> str:
    """Return n characters."""
    return "y" * n


def _run(loop, llm, monkeypatch, context_tokens):
    from gotham.harness.loop.model import loop_model

    # the installed settings are read on each run (D-140)
    monkeypatch.setattr(loop_model(loop).settings, "LLM_CONTEXT_TOKENS", context_tokens)
    if loop == "filings":
        from gotham.harness.loop import filings_loop as mod

        return mod.run_agent_loop("S", "START", [big], chat_llm=llm, ticker="T")
    from gotham.harness.loop import earnings_loop as mod

    monkeypatch.setattr(mod, "build_chat_llm", lambda: llm)
    return mod.run_agent_loop(
        "S",
        "START",
        [big],
        ticker="T",
        parse_final_result=lambda s: {"ok": s},
        recovery_regex=re.compile(r"\{.*\}", re.S),
    )


@pytest.mark.parametrize(
    ("loop", "fin"),
    [("filings", "finalize_review"), ("earnings", "finalize_extraction")],
)
def test_loops_compact_before_the_call(loop, fin, monkeypatch):
    llm = ScriptedChatModel(
        [
            tool_call("big", n=7000),
            tool_call("big", n=7000),
            tool_call("big", n=10),
            finalize({"a": 1}, name=fin),
        ]
    )
    _run(loop, llm, monkeypatch, context_tokens=3000)
    last = llm.calls[-1].messages
    tools = [m for m in last if isinstance(m, ToolMessage)]
    assert tools[0].content.startswith(compaction.STUB_PREFIX)
    assert budget.estimate_tokens(last) <= 3000


@pytest.mark.parametrize("loop", ["filings", "earnings"])
def test_loops_raise_typed_overflow_when_compaction_is_not_enough(loop, monkeypatch):
    llm = ScriptedChatModel([tool_call("big", n=50_000), finalize({"a": 1})])
    with pytest.raises(AgentContextOverflowError):
        _run(loop, llm, monkeypatch, context_tokens=1000)  # > the capped result
    assert llm.call_count == 1  # the oversize request is never sent


@pytest.mark.parametrize("loop", ["filings", "earnings"])
def test_default_budget_leaves_requests_untouched(loop, monkeypatch):
    llm = ScriptedChatModel(
        [
            tool_call("big", n=7000),
            finalize(
                {"a": 1},
                name="finalize_review" if loop == "filings" else "finalize_extraction",
            ),
        ]
    )
    _run(loop, llm, monkeypatch, context_tokens=100_000)
    tools = [m for m in llm.calls[-1].messages if isinstance(m, ToolMessage)]
    assert not tools[0].content.startswith(compaction.STUB_PREFIX)
