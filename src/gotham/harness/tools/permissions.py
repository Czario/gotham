"""Tool permissions: ``read`` / ``write`` / ``destructive`` (Stage 4, C6).

Every tool is ``read`` unless marked. Marks are stored in the LangChain tool's
``metadata`` (not part of the argument schema the model sees). C6 declares
them only, so behavior is unchanged; Stage 5 (SEC-6) enforces them with
``denied_message`` in a before-tool callback, and ``destructive`` tools then
need an explicit grant for the run.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Collection, Optional


class ToolPermission(str, Enum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


def mark(tool: Any, permission: ToolPermission) -> Any:
    """Record *permission* on *tool*; return the same tool."""
    tool.metadata = {**(tool.metadata or {}), "permission": permission.value}
    return tool


def permission_of(tool: Any) -> ToolPermission:
    meta = getattr(tool, "metadata", None) or {}
    return ToolPermission(meta.get("permission", ToolPermission.READ.value))


def denied_message(tool: Any, granted: Collection[ToolPermission]) -> Optional[str]:
    """Error text for the model if *tool* needs a permission not in *granted*."""
    needed = permission_of(tool)
    if needed is ToolPermission.READ or needed in granted:
        return None
    return (
        f"Tool error: {tool.name} needs '{needed.value}' permission, "
        "not granted for this run."
    )
