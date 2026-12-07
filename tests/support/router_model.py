"""A "router" fake chat model that finalizes whatever agent is asking.

Each agent binds its own finalize tool (finalize_review, finalize_decision,
finalize_guidance, finalize_hierarchy, exit_loop, ...).  The router answers with
a canned, valid payload for that tool, so whole graphs run offline.  Used by
the e2e tests and the filings-graph unit tests (F6, D-126).
"""

from __future__ import annotations

import json

import pytest
from gotham.harness.models.messages import AIMessage

from tests.support.fake_llm import ScriptedChatModel, install_chat_llm

DEFAULT_PAYLOADS = {
    "finalize_decision": {"action": "write", "reason": "e2e", "confidence": 0.9},
    "finalize_guidance": {"guidance": []},
    "finalize_hierarchy": {"confirmed": True},
    "finalize_review": {"ok": True},
}


class RouterModel(ScriptedChatModel):
    """Set ``payloads["propose_hierarchy"]`` to a row list to have the
    hierarchy agent propose a tree before finalizing."""

    def __init__(self, payloads: dict | None = None):
        self.payloads = {**DEFAULT_PAYLOADS, **(payloads or {})}
        super().__init__([self._reply], repeat_last=True)

    def _reply(self, messages):
        names = [getattr(t, "name", str(t)) for t in self.bound_tools]
        rows = self.payloads.get("propose_hierarchy")
        already = any(
            tc.get("name") == "propose_hierarchy"
            for m in messages
            for tc in (getattr(m, "tool_calls", None) or [])
        )
        if rows is not None and "propose_hierarchy" in names and not already:
            args = {"rows_json": json.dumps(rows), "dims_json": "[]"}
            return AIMessage(
                content="",
                tool_calls=[{"name": "propose_hierarchy", "args": args, "id": "e2e-p"}],
            )
        target = next((n for n in names if n.startswith("finalize")), None) or (
            "exit_loop" if "exit_loop" in names else None
        )
        if target is None:
            return AIMessage(content=json.dumps(self.payloads.get("__text__", {})))
        args = (
            {}
            if target == "exit_loop"
            else {"result_json": json.dumps(self.payloads.get(target, {}))}
        )
        return AIMessage(
            content="", tool_calls=[{"name": target, "args": args, "id": "e2e"}]
        )

    def finalize_targets(self) -> list[str]:
        out = []
        for c in self.calls:
            fin = [n for n in c.tool_names if n.startswith("finalize")]
            out.append(
                fin[0] if fin else ("exit_loop" if "exit_loop" in c.tool_names else "-")
            )
        return out


def install_router(monkeypatch, payloads: dict | None = None) -> RouterModel:
    model = RouterModel(payloads)
    install_chat_llm(monkeypatch, model, pipeline="both")
    return model


@pytest.fixture
def router(monkeypatch):
    return install_router(monkeypatch)
