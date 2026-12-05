"""Tool lookup and invocation shared by the agent loops (Stage 4, C6).

Behavior kept from both loops: the first tool with a name wins, an exception
becomes the result ``"Tool error: <exc>"``, and an unknown name becomes
``"Unknown tool: <name>"``. ``KeyboardInterrupt``/``SystemExit`` propagate.
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Optional


class ToolRegistry:
    """The tools bound to one agent run, looked up by name."""

    def __init__(self, tools: Iterable[Any]) -> None:
        self.tools = list(tools)

    @property
    def names(self) -> list[str]:
        return [t.name for t in self.tools]

    def duplicate_names(self) -> list[str]:
        seen: set[str] = set()
        dups: list[str] = []
        for name in self.names:
            if name in seen and name not in dups:
                dups.append(name)
            seen.add(name)
        return dups

    def get(self, name: str) -> Optional[Any]:
        return next((t for t in self.tools if t.name == name), None)

    def invoke(self, name: str, args: Any) -> tuple[Any, float]:
        """Run tool *name*; return its result (or error text) and seconds taken."""
        tool = self.get(name)
        if tool is None:
            return f"Unknown tool: {name}", 0.0
        started = time.perf_counter()
        try:
            result = tool.invoke(args)
        except Exception as exc:  # noqa: BLE001 — the model sees the error
            result = f"Tool error: {exc}"
        return result, time.perf_counter() - started
