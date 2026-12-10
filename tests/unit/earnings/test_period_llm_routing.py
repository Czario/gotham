"""Period detection can run on its own provider and model (D-194)."""

from gotham.harness.loop import earnings_loop as loop


def _capture(monkeypatch):
    calls = {}

    def fake_build(**kw):
        calls["build"] = kw
        return object()

    monkeypatch.setattr(loop, "build_chat_llm", fake_build)
    monkeypatch.setattr(loop, "run_loop", lambda *a, **k: {"ok": 1})
    return calls


def test_a_routed_loop_builds_the_chat_model_with_that_provider_and_model(monkeypatch):
    calls = _capture(monkeypatch)
    loop.run_agent_loop("s", "m", [], llm_provider="ollama", llm_model="granite4.2:3b")
    assert calls["build"] == {"provider": "ollama", "model": "granite4.2:3b"}


def test_without_routing_the_default_model_is_used(monkeypatch):
    calls = _capture(monkeypatch)
    loop.run_agent_loop("s", "m", [])
    assert calls["build"] == {}
