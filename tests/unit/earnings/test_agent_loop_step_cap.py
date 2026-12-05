"""The earnings agent loop must stop even if the model never finalizes."""

from __future__ import annotations

import pytest
from gotham.harness.models.messages import AIMessage

from gotham.infrastructure.config import earnings as config
from gotham.harness.loop import earnings_loop as loop


class _NeverFinalizes:
    def __init__(self, tool_calls):
        self.tool_calls = tool_calls
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls += 1
        assert self.calls <= 100, "loop is not bounded"
        return AIMessage(content="thinking", tool_calls=self.tool_calls)


@pytest.mark.parametrize(
    "tool_calls",
    [[], [{"name": "missing_tool", "args": {}, "id": "1"}]],
    ids=["no-tool-calls", "endless-tool-calls"],
)
@pytest.mark.parametrize("max_steps, expected", [(None, 4), (2, 2)])
def test_loop_stops_at_step_cap(monkeypatch, tool_calls, max_steps, expected):
    llm = _NeverFinalizes(tool_calls)
    monkeypatch.setattr(config, "AGENT_MAX_STEPS", 4)
    monkeypatch.setattr(loop, "build_chat_llm", lambda: llm)

    assert loop.run_agent_loop("system", "start", [], max_steps=max_steps) is None
    assert llm.calls == expected
