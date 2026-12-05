"""The only builder of model-facing messages (Stage 4, C7).

Agents hand over their system prompt and first user message as text; this
module turns them into the messages the model receives. Prompt *content*
stays with each agent; nothing here rewrites it (byte-identical prompts are
pinned by the CTX goldens).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage


def initial_messages(system_prompt: str, first_user_message: str) -> list[BaseMessage]:
    """The conversation an agent run starts with: system prompt, then user turn."""
    return [
        SystemMessage(content=system_prompt),
        HumanMessage(content=first_user_message),
    ]


def user_message(text: str) -> HumanMessage:
    """A later user turn (e.g. a loop's nudge to use tools)."""
    return HumanMessage(content=text)
