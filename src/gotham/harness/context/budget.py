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


__all__ = ["CHARS_PER_TOKEN", "estimate_tokens", "message_chars"]
