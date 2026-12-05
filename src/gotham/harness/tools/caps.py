"""Per-tool result caps (Stage 4, C6).

A tool's string result longer than its cap is cut and marked, so one call
cannot flood the model's context. Each agent loop passes its own cap table.
"""

from __future__ import annotations

from typing import Any, Mapping

DEFAULT_TOOL_RESULT_CAP = 8_000
TRUNCATION_MARKER = "\n... (truncated)"


def cap_tool_result(
    tool_name: str,
    result: Any,
    caps: Mapping[str, int],
    *,
    default: int = DEFAULT_TOOL_RESULT_CAP,
) -> Any:
    """Cut a string result to the tool's cap; other results pass through."""
    if isinstance(result, str):
        cap = caps.get(tool_name, default)
        if len(result) > cap:
            return result[:cap] + TRUNCATION_MARKER
    return result
