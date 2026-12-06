"""Deterministic compaction of an agent transcript (HAR-1, D-83).

When the estimated request is over budget, the tool results the model has
already answered (every tool message before the latest assistant turn) are
replaced, oldest first, by a one-line stub that keeps the ``tool_call_id``,
so the call/result pairing the providers require stays valid. The system
prompt, the user turns, assistant turns and the latest round are never
changed. If the request is still over budget, ``ContextOverflowError``.
"""

from __future__ import annotations

from typing import Any

from gotham.domain.errors import ContextOverflowError
from gotham.harness.context.budget import estimate_tokens
from gotham.harness.models.messages import AIMessage, ToolMessage

STUB_PREFIX = "[tool result removed to fit the context window"


def _stub(message: ToolMessage) -> ToolMessage:
    size = len(str(message.content))
    return ToolMessage(
        content=f"{STUB_PREFIX}: {size} chars; call the tool again if it is needed]",
        tool_call_id=message.tool_call_id,
    )


def compact(messages: list[Any], *, max_tokens: int) -> tuple[list[Any], int]:
    """``(messages, removed)``: *messages* itself when under budget, else a
    new list with consumed tool results stubbed. Never mutates the input."""
    tokens = estimate_tokens(messages)
    if tokens <= max_tokens:
        return messages, 0
    last_ai = max(
        (i for i, m in enumerate(messages) if isinstance(m, AIMessage)), default=-1
    )
    out = list(messages)
    removed = 0
    for i in range(last_ai):
        message = out[i]
        if not isinstance(message, ToolMessage) or str(message.content).startswith(
            STUB_PREFIX
        ):
            continue
        out[i] = _stub(message)
        removed += 1
        tokens = estimate_tokens(out)
        if tokens <= max_tokens:
            return out, removed
    raise ContextOverflowError(
        f"context window exceeded: estimated {tokens} tokens > budget {max_tokens} "
        f"after removing {removed} consumed tool result(s)"
    )


__all__ = ["STUB_PREFIX", "compact"]
