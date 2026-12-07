"""SEC-6a (D-101): tool permissions are enforced, not only declared.

A run grants ``read`` and ``write`` by default; a ``destructive`` tool runs
only when the run grants it explicitly. A refused tool is not executed and
the model gets a tool error. The dead ``AGENT_MODE`` flag is gone.
"""

from __future__ import annotations

import pytest

from gotham.harness.tools.permissions import ToolPermission, mark
from gotham.harness.tools.registry import DEFAULT_GRANTS, ToolRegistry
from gotham.harness.tools.schema import tool
from tests.support.fake_llm import ScriptedChatModel, finalize, tool_call


def _tools(calls: list[str]):
    @tool
    def look(x: str) -> str:
        """Read something."""
        calls.append("look")
        return f"saw {x}"

    @tool
    def note(x: str) -> str:
        """Stage a note."""
        calls.append("note")
        return "noted"

    @tool
    def wipe(x: str) -> str:
        """Delete stored rows."""
        calls.append("wipe")
        return "wiped"

    return (
        look,
        mark(note, ToolPermission.WRITE),
        mark(wipe, ToolPermission.DESTRUCTIVE),
    )


def test_default_grants_are_read_and_write():
    assert DEFAULT_GRANTS == frozenset({ToolPermission.READ, ToolPermission.WRITE})


def test_read_and_write_tools_run_by_default():
    calls: list[str] = []
    reg = ToolRegistry(_tools(calls))
    assert reg.invoke("look", {"x": "a"})[0] == "saw a"
    assert reg.invoke("note", {"x": "a"})[0] == "noted"
    assert calls == ["look", "note"]


def test_destructive_tool_is_refused_without_a_grant():
    calls: list[str] = []
    reg = ToolRegistry(_tools(calls))
    result, _ = reg.invoke("wipe", {"x": "a"})
    assert result == (
        "Tool error: wipe needs 'destructive' permission, not granted for this run."
    )
    assert calls == []


def test_destructive_tool_runs_when_granted():
    calls: list[str] = []
    reg = ToolRegistry(
        _tools(calls), granted={*DEFAULT_GRANTS, ToolPermission.DESTRUCTIVE}
    )
    assert reg.invoke("wipe", {"x": "a"})[0] == "wiped"
    assert calls == ["wipe"]


def test_a_narrower_grant_refuses_write_tools():
    calls: list[str] = []
    reg = ToolRegistry(_tools(calls), granted={ToolPermission.READ})
    assert reg.invoke("note", {"x": "a"})[0].startswith(
        "Tool error: note needs 'write'"
    )
    assert calls == []


# ── both agent loops ─────────────────────────────────────────────────────────


def _run(loop_name: str, llm, tools, monkeypatch, **kw):
    if loop_name == "filings":
        from gotham.harness.loop import filings_loop as fa

        return fa.run_agent_loop("SYSTEM", "START", list(tools), chat_llm=llm, **kw)
    import json
    import re

    from gotham.harness.loop import earnings_loop as ea

    monkeypatch.setattr(ea, "build_chat_llm", lambda: llm)
    return ea.run_agent_loop(
        "SYSTEM",
        "START",
        list(tools),
        parse_final_result=lambda s: json.loads(s),
        recovery_regex=re.compile(r"\{.*\}", re.DOTALL),
        **kw,
    )


@pytest.mark.parametrize(
    ("loop_name", "finalize_name"),
    [("filings", "finalize_review"), ("earnings", "finalize_extraction")],
)
@pytest.mark.parametrize("granted", [False, True])
def test_loops_refuse_destructive_tools_unless_granted(
    loop_name, finalize_name, granted, monkeypatch
):
    calls: list[str] = []
    llm = ScriptedChatModel(
        [
            tool_call("wipe", x="rows"),
            finalize({"done": True}, name=finalize_name),
        ]
    )
    kw = (
        {"granted_permissions": {*DEFAULT_GRANTS, ToolPermission.DESTRUCTIVE}}
        if granted
        else {}
    )
    _run(loop_name, llm, _tools(calls), monkeypatch, **kw)
    assert calls == (["wipe"] if granted else [])
    tool_results = [
        str(getattr(m, "content", ""))
        for m in llm.calls[1].messages
        if type(m).__name__ == "ToolMessage"
    ]
    refused = [r for r in tool_results if "needs 'destructive' permission" in r]
    assert bool(refused) is (not granted)


# ── the dead flag ────────────────────────────────────────────────────────────


def test_agent_mode_flag_is_gone():
    from gotham.infrastructure.config import filings
    from gotham.infrastructure.config.settings import Settings

    assert "agent_mode" not in Settings.model_fields
    assert not hasattr(filings, "AGENT_MODE")
    assert "AGENT_MODE" not in filings.__all__
