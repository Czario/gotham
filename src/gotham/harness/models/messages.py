"""Conversation messages the agent loops keep and the chat clients send (C8f).

Replace LangChain's message classes with the same names and the fields the
loops use. As in LangChain, an ``AIMessage``'s tool calls are normalized to
``{"name", "args", "id", "type": "tool_call"}`` and its invalid tool calls
(arguments the provider sent that are not valid JSON) to
``{"name", "args", "id", "error", "type": "invalid_tool_call"}``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional, Union


def _tool_call(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": call.get("name"),
        "args": call.get("args"),
        "id": call.get("id"),
        "type": "tool_call",
    }


def _invalid_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": call.get("name"),
        "args": call.get("args"),
        "id": call.get("id"),
        "error": call.get("error"),
        "type": "invalid_tool_call",
    }


@dataclass
class SystemMessage:
    content: Any = ""
    type: ClassVar[str] = "system"


@dataclass
class HumanMessage:
    content: Any = ""
    type: ClassVar[str] = "human"


@dataclass
class AIMessage:
    content: Any = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    invalid_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage_metadata: Optional[dict[str, Any]] = None
    response_metadata: dict[str, Any] = field(default_factory=dict)
    id: Optional[str] = None
    #: A thinking model's reasoning (DeepSeek ``reasoning_content``); sent back
    #: with this turn's tool calls (HAR-17, D-94).
    reasoning_content: Optional[str] = None
    type: ClassVar[str] = "ai"

    def __post_init__(self) -> None:
        self.tool_calls = [_tool_call(c) for c in self.tool_calls or []]
        self.invalid_tool_calls = [
            _invalid_tool_call(c) for c in self.invalid_tool_calls or []
        ]


@dataclass
class ToolMessage:
    content: Any = ""
    tool_call_id: str = ""
    type: ClassVar[str] = "tool"

    def __post_init__(self) -> None:
        if not isinstance(self.content, (str, list)):
            self.content = str(self.content)
        self.tool_call_id = str(self.tool_call_id)


BaseMessage = Union[SystemMessage, HumanMessage, AIMessage, ToolMessage]

__all__ = [
    "AIMessage",
    "BaseMessage",
    "HumanMessage",
    "SystemMessage",
    "ToolMessage",
]
