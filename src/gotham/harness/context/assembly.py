"""The only builder of model-facing messages (Stage 4, C7).

Agents hand over their system prompt and first user message as text; this
module turns them into the messages the model receives. Prompt *content*
stays with each agent; nothing here rewrites it (byte-identical prompts are
pinned by the CTX goldens).
"""

from __future__ import annotations

from gotham.harness.models.messages import BaseMessage, HumanMessage, SystemMessage


def initial_messages(system_prompt: str, first_user_message: str) -> list[BaseMessage]:
    """The conversation an agent run starts with: system prompt, then user turn."""
    return [
        SystemMessage(content=system_prompt),
        HumanMessage(content=first_user_message),
    ]


def user_message(text: str) -> HumanMessage:
    """A later user turn (e.g. a loop's nudge to use tools)."""
    return HumanMessage(content=text)


def adk_instruction(system_prompt: str) -> dict:
    """``LlmAgent`` keyword arguments carrying *system_prompt* verbatim.

    A callable instruction is not templated by ADK, so ``{...}`` in a prompt
    (JSON examples) is never replaced with session state.
    """

    def _instruction(_context) -> str:
        return system_prompt

    return {"instruction": _instruction}


def set_system_instruction(llm_request, system_prompt: str) -> None:
    """Send exactly *system_prompt* as the system instruction.

    ADK appends its own identity text ("You are an agent. Your internal name
    is ...") to the instruction; the model must see only the agent's prompt.
    """
    llm_request.config.system_instruction = system_prompt
