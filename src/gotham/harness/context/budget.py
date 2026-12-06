"""Token estimate for a request (HAR-1, D-83).

Provider-agnostic and deliberately conservative: about 3.5 characters per
token (English/JSON text runs 3.5-4.5 on the tokenizers in use), plus a small
per-message overhead. It decides when to compact; the provider's own count
is recorded afterwards in the usage records (OBS-1).
"""

from __future__ import annotations

import json
import math
from typing import Any, Iterable

CHARS_PER_TOKEN = 3.5
MESSAGE_OVERHEAD_TOKENS = 4


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str, ensure_ascii=False)


def message_chars(message: Any) -> int:
    chars = len(_text(getattr(message, "content", "") or ""))
    for call in getattr(message, "tool_calls", None) or []:
        chars += len(str(call.get("name") or "")) + len(_text(call.get("args") or {}))
    return chars


def estimate_tokens(messages: Iterable[Any]) -> int:
    total = 0
    for message in messages:
        total += math.ceil(message_chars(message) / CHARS_PER_TOKEN)
        total += MESSAGE_OVERHEAD_TOKENS
    return total


#: Tokens kept free for the model's reply when the window is the limit.
OUTPUT_RESERVE_TOKENS = 4096


def agent_context_tokens(
    provider: str,
    context_tokens: int,
    ollama_num_ctx: int,
    *,
    output_reserve: int = OUTPUT_RESERVE_TOKENS,
) -> int:
    """The agent loops' request budget (HAR-1/HAR-2): ``LLM_CONTEXT_TOKENS``,
    and for Ollama never more than its window minus the reply reserve, so a
    prompt is compacted or refused instead of silently truncated by Ollama.
    *output_reserve* is the reply cap (``LLM_MAX_OUTPUT_TOKENS``, HAR-15a)."""
    if str(provider or "").lower() == "ollama":
        return min(
            context_tokens, ollama_num_ctx - (output_reserve or OUTPUT_RESERVE_TOKENS)
        )
    return context_tokens


__all__ = [
    "CHARS_PER_TOKEN",
    "OUTPUT_RESERVE_TOKENS",
    "agent_context_tokens",
    "estimate_tokens",
    "message_chars",
]
