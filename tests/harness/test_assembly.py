"""harness/context/assembly.py: the only builder of model-facing messages (C7)."""

from __future__ import annotations

from gotham.harness.models.messages import HumanMessage, SystemMessage

from gotham.harness.context.assembly import initial_messages, user_message


def test_initial_messages_are_system_then_user_verbatim():
    system = "You are {careful}.\n\nRules:\n- a"
    msgs = initial_messages(system, "Filing text {x}")
    assert [type(m) for m in msgs] == [SystemMessage, HumanMessage]
    assert [m.content for m in msgs] == [system, "Filing text {x}"]


def test_user_message():
    msg = user_message("Use your tools, then call finalize_review when done.")
    assert isinstance(msg, HumanMessage)
    assert msg.content == "Use your tools, then call finalize_review when done."


def test_adk_instruction_is_verbatim_and_never_templated():
    import asyncio

    from gotham.harness.context.assembly import adk_instruction

    kwargs = adk_instruction('Return JSON like {"a": {state_key}}')
    provider = kwargs["instruction"]
    assert callable(provider)  # ADK does not template provider output
    result = provider(None)
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    assert result == 'Return JSON like {"a": {state_key}}'


def test_set_system_instruction_replaces_adk_identity_text():
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types

    from gotham.harness.context.assembly import set_system_instruction

    req = LlmRequest(
        config=types.GenerateContentConfig(
            system_instruction='SYSTEM\n\nYou are an agent. Your internal name is "x".'
        )
    )
    set_system_instruction(req, "SYSTEM")
    assert req.config.system_instruction == "SYSTEM"
