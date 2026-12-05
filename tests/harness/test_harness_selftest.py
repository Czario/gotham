"""Self-tests for the test harness: fakes, guards, record/replay, goldens."""

from __future__ import annotations

import json
import socket

import pytest
from gotham.harness.models.messages import AIMessage, HumanMessage, SystemMessage

from tests.support import guards
from tests.support.fake_llm import (
    ScriptExhausted,
    ScriptedChatModel,
    ScriptedTextLLM,
    finalize,
    install_chat_llm,
    text,
    tool_call,
)
from tests.support.replay import Cassette, CassetteMiss, ReplayChatModel, request_key


def test_scripted_chat_model_replays_and_records():
    llm = ScriptedChatModel([tool_call("search", query="x"), finalize({"a": 1})])
    bound = llm.bind_tools([type("T", (), {"name": "search"})()])
    first = bound.invoke([SystemMessage("s"), HumanMessage("h")])
    assert first.tool_calls[0]["name"] == "search"
    assert bound.invoke([SystemMessage("s")]).tool_calls[0]["args"] == {
        "result_json": '{"a": 1}'
    }
    assert llm.call_count == 2
    assert llm.calls[0].tool_names == ["search"]
    with pytest.raises(ScriptExhausted):
        llm.invoke([])


def test_scripted_chat_model_can_raise_and_repeat():
    llm = ScriptedChatModel([RuntimeError("boom")])
    with pytest.raises(RuntimeError):
        llm.invoke([])
    rep = ScriptedChatModel([text("a"), tool_call("t")], repeat_last=True)
    ids = {rep.invoke([]).content for _ in range(1)}
    calls = [rep.invoke([]) for _ in range(3)]
    assert len({c.tool_calls[0]["id"] for c in calls}) == 3  # fresh ids per turn
    assert ids == {"a"}


def test_scripted_text_llm():
    llm = ScriptedTextLLM(['{"ok": true}', lambda p: p.upper()])
    assert llm.invoke("p1") == '{"ok": true}'
    assert llm.invoke("abc") == "ABC"
    assert llm.prompts == ["p1", "abc"]


def test_install_chat_llm_patches_both_pipelines(monkeypatch):
    import gotham.harness.loop.earnings_loop as ea_loop
    import gotham.harness.loop.filings_loop as fa_loop

    llm = install_chat_llm(monkeypatch, ScriptedChatModel([]))
    assert fa_loop.build_chat_llm(role="x") is llm
    assert ea_loop.build_chat_llm() is llm


def test_network_guard_blocks_external_hosts():
    with pytest.raises(guards.NetworkBlocked):
        socket.create_connection(("93.184.216.34", 443), timeout=1)


def test_network_guard_allows_loopback():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        conn = socket.create_connection(srv.getsockname(), timeout=1)
        conn.close()
    finally:
        srv.close()


@pytest.mark.parametrize("kind", ["openai_chat", "ollama_chat", "ollama_text"])
def test_provider_guard_blocks_real_sdk_calls(kind):
    from gotham.infrastructure.llm.clients import OllamaChat, OllamaText, OpenAIChat

    url = "https://api.invalid/v1"
    model = {
        "openai_chat": lambda: OpenAIChat(
            model="x", api_key="k", base_url=url, timeout=1.0, max_retries=0
        ),
        "ollama_chat": lambda: OllamaChat(model="x", base_url=url),
        "ollama_text": lambda: OllamaText(model="x", base_url=url),
    }[kind]()
    with pytest.raises(guards.RealProviderCallBlocked):
        model.invoke("hi")


def test_environment_is_isolated():
    import os

    assert os.environ["MONGODB_URI"].startswith("mongodb://127.0.0.1:9/")
    assert os.environ["DEEPSEEK_API_KEY"] == "test-key-not-real"
    import dotenv

    assert dotenv.load_dotenv() is False  # never reads the developer's .env


# ── record / replay ──────────────────────────────────────────────────────────


class _RealStub:
    """Stands in for a real provider while recording."""

    def __init__(self, replies):
        self.replies = list(replies)

    def bind_tools(self, tools, **_):
        return self

    def invoke(self, messages):
        return self.replies.pop(0)


def test_record_then_replay_roundtrip(tmp_path, monkeypatch):
    cas = Cassette(path=tmp_path / "c.json")
    msgs = [SystemMessage("sys"), HumanMessage("question")]
    monkeypatch.setenv("GOTHAM_LLM_RECORD", "1")
    rec = ReplayChatModel(
        cas,
        real_model=_RealStub(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "finalize_review",
                            "args": {"result_json": "{}"},
                            "id": "abc",
                        }
                    ],
                )
            ]
        ),
    )
    rec.bind_tools([type("T", (), {"name": "finalize_review"})()]).invoke(msgs)
    assert (
        json.loads((tmp_path / "c.json").read_text())["interactions"][0]["key"]
        == rec.keys_used[0]
    )

    monkeypatch.setenv("GOTHAM_LLM_RECORD", "0")
    saved = json.loads((tmp_path / "c.json").read_text())["interactions"]
    replay = ReplayChatModel(Cassette(path=tmp_path / "c.json", interactions=saved))
    out = replay.bind_tools([type("T", (), {"name": "finalize_review"})()]).invoke(msgs)
    assert out.tool_calls[0]["name"] == "finalize_review"


def test_replay_miss_is_loud(tmp_path):
    replay = ReplayChatModel(Cassette(path=tmp_path / "empty.json"))
    with pytest.raises(CassetteMiss):
        replay.bind_tools([]).invoke([HumanMessage("unrecorded")])


def test_request_key_ignores_tool_call_ids():
    a = AIMessage(content="", tool_calls=[{"name": "t", "args": {"x": 1}, "id": "1"}])
    b = AIMessage(content="", tool_calls=[{"name": "t", "args": {"x": 1}, "id": "2"}])
    assert request_key([a], ["t"]) == request_key([b], ["t"])
    assert request_key([a], ["t"]) != request_key([a], ["u"])


def test_committed_cassettes_replay(monkeypatch):
    """The demo cassette in tests/cassettes drives the filings loop offline."""
    from gotham.harness.loop.filings_loop import run_agent_loop

    llm = ReplayChatModel("filings_loop_demo")
    out = run_agent_loop("You are a test agent.", "Return ok.", [], chat_llm=llm)
    assert out == {"ok": True}
