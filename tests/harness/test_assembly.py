"""harness/context/assembly.py: the only builder of model-facing messages (C7)."""

from __future__ import annotations

from langchain_core.messages import HumanMessage, SystemMessage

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
