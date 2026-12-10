"""Switching LLM_PROVIDER to ollama needs no other env change (D-195)."""

from gotham.infrastructure.config.settings import Settings


def _settings(monkeypatch, provider):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("MODEL_NAME", "granite4.2:8b")
    monkeypatch.setenv("HIERARCHY_MODEL", "deepseek-reasoner")
    monkeypatch.setenv("GUIDANCE_MODEL", "deepseek-chat")
    return Settings.from_env()


def test_ollama_uses_the_one_model_for_every_role(monkeypatch):
    s = _settings(monkeypatch, "ollama")
    for role in (None, "hierarchy", "review", "html_extract", "guidance"):
        assert s.get_model_name("ollama", role=role) == "granite4.2:8b"


def test_hosted_providers_still_use_role_models(monkeypatch):
    s = _settings(monkeypatch, "deepseek")
    assert s.get_model_name("deepseek", role="hierarchy") == "deepseek-reasoner"
    assert s.get_model_name("deepseek", role="guidance") == "deepseek-chat"


def test_no_provider_or_model_is_built_in(monkeypatch):
    for k in (
        "LLM_PROVIDER",
        "MODEL_NAME",
        "OLLAMA_MODEL",
        "DEEPSEEK_MODEL",
        "GROQ_MODEL",
        "GEMINI_MODEL",
    ):
        monkeypatch.delenv(k, raising=False)
    s = Settings.from_env()
    assert s.llm_provider == ""
    assert not (s.deepseek_model or s.groq_model or s.gemini_model or s.ollama_model)


def test_a_routed_ollama_loop_is_budgeted_by_the_ollama_window():
    from gotham.harness.context.budget import agent_context_tokens

    assert agent_context_tokens("ollama", 100000, 65536, output_reserve=8192) == 57344
    assert agent_context_tokens("deepseek", 100000, 65536) == 100000


def test_the_earnings_chat_wrapper_passes_the_model_through(monkeypatch):
    from gotham.infrastructure.llm import factory

    seen = {}
    monkeypatch.setattr(factory, "build_chat_llm", lambda **kw: seen.update(kw))
    factory.build_earnings_chat_llm(provider="ollama", model="granite4.2:3b")
    assert seen["model"] == "granite4.2:3b" and seen["profile"] == "earnings"
