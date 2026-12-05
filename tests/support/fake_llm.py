"""Deterministic fake LLM providers.

Both agent loops (``filings_agent.agent.loop`` and ``earnings_agents.agent.loop``)
only need a chat model with ``bind_tools(tools) -> model`` and
``invoke(messages) -> AIMessage``.  The one-shot paths (``build_llm``) need an
object with ``invoke(prompt: str) -> str``.  The fakes here implement exactly
those contracts, script their replies, and record every call so tests can
assert on the context the model *would* have seen.

Typical use::

    llm = ScriptedChatModel([
        tool_call("search", query="Revenue"),
        finalize('{"revenue": 1}', name="finalize_extraction"),
    ])
    install_chat_llm(monkeypatch, llm, pipeline="earnings")
"""

from __future__ import annotations

import copy
import itertools
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from gotham.harness.models.messages import AIMessage, BaseMessage

_ids = itertools.count(1)


def _next_id() -> str:
    return f"call_{next(_ids)}"


# ── reply builders ───────────────────────────────────────────────────────────


def text(content: str) -> AIMessage:
    """A plain assistant reply with no tool calls."""
    return AIMessage(content=content)


def tool_call(name: str, _id: str | None = None, **args: Any) -> AIMessage:
    """An assistant reply that calls one tool."""
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": args, "id": _id or _next_id()}]
    )


def tool_calls(*calls: tuple[str, dict[str, Any]]) -> AIMessage:
    """An assistant reply that calls several tools in one turn."""
    return AIMessage(
        content="",
        tool_calls=[{"name": n, "args": a, "id": _next_id()} for n, a in calls],
    )


def finalize(result: str | dict, name: str = "finalize_review") -> AIMessage:
    """An assistant reply that calls the terminal finalize tool."""
    payload = result if isinstance(result, str) else json.dumps(result)
    return tool_call(name, result_json=payload)


def invalid_tool_call(name: str, error: str = "bad args") -> AIMessage:
    """An assistant reply whose tool call failed provider-side parsing."""
    return AIMessage(
        content="",
        invalid_tool_calls=[
            {"name": name, "args": "{not json", "id": _next_id(), "error": error}
        ],
    )


class ScriptExhausted(AssertionError):
    """The agent asked for more turns than the test scripted."""


# ── chat model ───────────────────────────────────────────────────────────────


@dataclass
class ChatCall:
    """One recorded ``invoke`` call."""

    messages: list[BaseMessage]
    tool_names: list[str]


@dataclass
class ScriptedChatModel:
    """Replays a fixed list of replies; records every call.

    A script item may be an ``AIMessage``, an ``Exception`` (raised on that
    turn), or a callable ``(messages) -> AIMessage`` for replies that depend on
    the conversation so far.  ``repeat_last=True`` keeps returning the final
    item, which is handy for "model never finalizes" tests.
    """

    script: list[Any]
    repeat_last: bool = False
    calls: list[ChatCall] = field(default_factory=list)
    bound_tools: list[Any] = field(default_factory=list)

    def bind_tools(self, tools: Iterable[Any], **_: Any) -> "ScriptedChatModel":
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages: list[BaseMessage], *_: Any, **__: Any) -> AIMessage:
        self.calls.append(
            ChatCall(
                messages=copy.deepcopy(list(messages)),
                tool_names=[getattr(t, "name", str(t)) for t in self.bound_tools],
            )
        )
        idx = len(self.calls) - 1
        if idx >= len(self.script):
            if not (self.repeat_last and self.script):
                raise ScriptExhausted(
                    f"scripted model called {idx + 1} times but only {len(self.script)} replies scripted"
                )
            item = self.script[-1]
        else:
            item = self.script[idx]
        if isinstance(item, BaseException):
            raise item
        if callable(item) and not isinstance(item, BaseMessage):
            item = item(messages)
        # Give every turn fresh tool-call ids so repeated items stay unique.
        if (
            self.repeat_last
            and idx >= len(self.script) - 1
            and getattr(item, "tool_calls", None)
        ):
            item = AIMessage(
                content=item.content,
                tool_calls=[{**tc, "id": _next_id()} for tc in item.tool_calls],
            )
        return item

    # Convenience views ------------------------------------------------------
    @property
    def call_count(self) -> int:
        return len(self.calls)

    def context_chars(self) -> list[int]:
        """Total characters sent on each call (a proxy for context size)."""
        return [sum(len(str(m.content)) for m in c.messages) for c in self.calls]


# ── one-shot text model (build_llm) ──────────────────────────────────────────


@dataclass
class ScriptedTextLLM:
    """Fake for ``build_llm()``'s ``invoke(prompt) -> str`` adapters."""

    replies: list[Any]
    prompts: list[str] = field(default_factory=list)

    def invoke(self, prompt: Any, *_: Any, **__: Any) -> str:
        self.prompts.append(prompt if isinstance(prompt, str) else str(prompt))
        if not self.replies:
            raise ScriptExhausted("ScriptedTextLLM has no replies left")
        item = self.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item(prompt) if callable(item) else item


# ── installation helpers ─────────────────────────────────────────────────────

# Every module that binds ``build_chat_llm`` / ``build_llm`` by name at import
# time.  Patching only ``*.llm`` would miss these references.
CHAT_LLM_SITES = {
    "filings": [
        ("gotham.infrastructure.llm.factory", "build_filings_chat_llm"),
        ("gotham.infrastructure.llm.factory", "build_chat_llm"),
        ("gotham.harness.loop.filings_loop", "build_chat_llm"),
    ],
    "earnings": [
        ("gotham.infrastructure.llm.factory", "build_earnings_chat_llm"),
        ("gotham.infrastructure.llm.factory", "build_chat_llm"),
        ("gotham.harness.loop.earnings_loop", "build_chat_llm"),
    ],
}


def install_chat_llm(monkeypatch, model: Any, pipeline: str = "both") -> Any:
    """Make ``build_chat_llm(...)`` return *model* for the chosen pipeline(s)."""
    import importlib

    pipelines = ["filings", "earnings"] if pipeline == "both" else [pipeline]
    factory: Callable[..., Any] = lambda *a, **k: model  # noqa: E731
    for p in pipelines:
        for mod_name, attr_name in CHAT_LLM_SITES[p]:
            mod = importlib.import_module(mod_name)
            monkeypatch.setattr(mod, attr_name, factory, raising=False)
    return model
