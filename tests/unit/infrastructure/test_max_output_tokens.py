"""HAR-15a (D-91): every model request carries an output-token cap."""

from __future__ import annotations

import pytest

from gotham.harness.context.budget import agent_context_tokens
from gotham.harness.models.registry import DEFAULT_MODEL_REGISTRY
from gotham.infrastructure.config import filings as filings_cfg
from gotham.infrastructure.llm import factory


@pytest.fixture
def cap(monkeypatch):
    monkeypatch.setattr(filings_cfg, "LLM_MAX_OUTPUT_TOKENS", 1234)
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(filings_cfg, "GROQ_API_KEY", "test-key", raising=False)
    return 1234


def test_the_spec_carries_the_cap(cap, monkeypatch):
    spec = factory.resolve_model_spec(profile="filings", provider="deepseek")
    assert spec.max_output_tokens == cap
    monkeypatch.setattr(filings_cfg, "LLM_MAX_OUTPUT_TOKENS", 0)
    assert factory.resolve_model_spec(provider="deepseek").max_output_tokens is None


@pytest.mark.parametrize("provider", ["deepseek", "groq"])
def test_openai_compatible_payloads_send_max_tokens(cap, provider):
    chat = factory.build_chat_llm(profile="filings", provider=provider)
    chat = getattr(chat, "_llm", chat)
    assert chat._payload("hi")["max_tokens"] == cap
    one_shot = factory.build_llm(profile="filings", provider=provider)
    inner = getattr(one_shot, "_llm", one_shot)
    inner = getattr(inner, "chat_model", None) or getattr(inner, "_chat", inner)
    assert inner._payload("hi")["max_tokens"] == cap


def test_ollama_options_send_num_predict(cap):
    chat = factory.build_chat_llm(profile="filings", provider="ollama")
    chat = getattr(chat, "_llm", chat)
    assert chat.options["num_predict"] == cap
    text = factory.build_llm(profile="filings", provider="ollama")
    text = getattr(text, "_llm", text)
    assert text.num_predict == cap


def test_litellm_and_gemini_requests_carry_the_cap():
    from gotham.infrastructure.llm.litellm_models import build_litellm_request_kwargs

    spec = DEFAULT_MODEL_REGISTRY.resolve(
        provider="deepseek", model_id="deepseek-chat", max_output_tokens=777
    )
    assert build_litellm_request_kwargs(spec)["max_tokens"] == 777
    off = DEFAULT_MODEL_REGISTRY.resolve(provider="deepseek", model_id="deepseek-chat")
    assert "max_tokens" not in build_litellm_request_kwargs(off)


def test_gemini_config_carries_the_cap():
    from gotham.infrastructure.llm.gemini import build_gemini_text_llm

    spec = DEFAULT_MODEL_REGISTRY.resolve(
        provider="gemini", model_id="gemini-2.5-flash", max_output_tokens=555
    )
    llm = build_gemini_text_llm(spec, api_key="test-key")
    assert llm._config.max_output_tokens == 555


def test_ollama_budget_reserves_the_output_cap():
    assert (
        agent_context_tokens("ollama", 100_000, 32_768, output_reserve=8192) == 24_576
    )
    assert (
        agent_context_tokens("deepseek", 100_000, 32_768, output_reserve=8192)
        == 100_000
    )
