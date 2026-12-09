"""Unit & request-level tests for Stage 4 C5 ADK BaseLlm providers and ModelRegistry."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.google_llm import Gemini

from gotham.harness.models.registry import (
    ModelRegistry,
    ModelSpec,
    normalize_provider,
)
from gotham.infrastructure.config import earnings as earnings_cfg
from gotham.infrastructure.config import filings as filings_cfg
from gotham.infrastructure.config.settings import Settings
from gotham.infrastructure.llm.cache import CachedLLM
from gotham.infrastructure.llm.factory import (
    build_adk_llm,
    build_chat_llm,
    build_earnings_chat_llm,
    build_earnings_llm,
    build_filings_chat_llm,
    build_filings_llm,
    build_llm,
    resolve_model_spec,
)
from gotham.infrastructure.llm.gemini import GeminiInvokeAdapter
from gotham.infrastructure.llm.litellm_models import (
    GothamLiteLlm,
    GroqInvokeAdapter,
    OpenAIInvokeAdapter,
)
from gotham.infrastructure.llm.rate_limit import GroqRateLimiter


def test_model_registry_resolves_all_providers_and_litellm_ids() -> None:
    registry = ModelRegistry()
    cases = [
        ("deepseek", "deepseek-chat", "deepseek/deepseek-chat"),
        ("groq", "meta-llama/llama-4-scout", "groq/meta-llama/llama-4-scout"),
        ("ollama", "qwen3:8b", "ollama_chat/qwen3:8b"),
        ("openai", "gpt-4o-mini", "openai/gpt-4o-mini"),
        ("anthropic", "claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
        ("gemini", "gemini-2.5-flash", "gemini/gemini-2.5-flash"),
    ]
    for provider, model_id, expected_litellm in cases:
        spec = registry.resolve(
            provider=provider,
            model_id=model_id,
            num_ctx=16384 if provider == "ollama" else None,
        )
        assert spec.provider == provider
        assert spec.litellm_model_id == expected_litellm
        if provider == "ollama":
            assert spec.capabilities.context_window == 16384
            assert spec.num_ctx == 16384

    assert normalize_provider("unknown-provider") == "ollama"


def test_model_registry_role_registration() -> None:
    registry = ModelRegistry()
    spec = ModelSpec(provider="deepseek", model_id="deepseek-reasoner", role="decide")
    registry.register("decide", spec)
    assert registry.get("DECIDE") == spec
    assert registry.resolve(provider="deepseek", model_id="", role="decide") == spec


def test_build_adk_llm_request_parameters_for_litellm_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(filings_cfg, "MODEL_NAME", "deepseek-chat")
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_THINKING", "disabled")
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_REASONING_EFFORT", "high")
    monkeypatch.setattr(filings_cfg, "LLM_CHAT_MAX_RETRIES", 1)

    settings = Settings(
        deepseek_api_key="test-ds-key",
        groq_api_key="test-groq-key",
        gemini_api_key="test-gemini-key",
    )

    ds_llm = build_adk_llm(
        profile="filings",
        provider="deepseek",
        format_json=True,
        settings=settings,
    )
    assert isinstance(ds_llm, BaseLlm)
    assert isinstance(ds_llm, GothamLiteLlm)
    assert ds_llm.model == "deepseek/deepseek-chat"
    assert ds_llm.request_kwargs == {
        "temperature": 0.0,
        "timeout": min(
            float(filings_cfg.DEEPSEEK_REQUEST_TIMEOUT),
            float(filings_cfg.FILINGS_LLM_REQUEST_TIMEOUT),
        ),
        "num_retries": 1,
        "api_key": "test-ds-key",
        "api_base": filings_cfg.DEEPSEEK_BASE_URL,
        "extra_body": {"thinking": {"type": "disabled"}},
        "max_tokens": filings_cfg.LLM_MAX_OUTPUT_TOKENS,  # HAR-15a
        "response_format": {"type": "json_object"},
    }

    groq_llm = build_adk_llm(
        profile="earnings",
        provider="groq",
        format_json=True,
        request_timeout=45.0,
        max_retries=0,
        settings=settings,
    )
    assert isinstance(groq_llm, GothamLiteLlm)
    assert groq_llm.model == f"groq/{earnings_cfg.GROQ_MODEL}"
    assert groq_llm.request_kwargs == {
        "temperature": 0.0,
        "timeout": 45.0,
        "num_retries": 0,
        "api_key": "test-groq-key",
        "api_base": earnings_cfg.GROQ_BASE_URL,
        "max_tokens": earnings_cfg.LLM_MAX_OUTPUT_TOKENS,
        "response_format": {"type": "json_object"},
    }

    ollama_llm = build_adk_llm(
        profile="earnings",
        provider="ollama",
        json_schema={"type": "object"},
    )
    assert isinstance(ollama_llm, GothamLiteLlm)
    assert ollama_llm.model == f"ollama_chat/{earnings_cfg.OLLAMA_MODEL}"
    assert ollama_llm.request_kwargs["num_ctx"] == earnings_cfg.OLLAMA_NUM_CTX
    assert ollama_llm.request_kwargs["format"] == {"type": "object"}

    claude_llm = build_adk_llm(
        profile="earnings",
        provider="anthropic",
        model="claude-sonnet-4-5",
        api_key="test-anthropic-key",
    )
    assert isinstance(claude_llm, GothamLiteLlm)
    assert claude_llm.model == "anthropic/claude-sonnet-4-5"
    assert claude_llm.request_kwargs["api_key"] == "test-anthropic-key"


def test_build_adk_llm_gemini_and_missing_key_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(gemini_api_key="test-gem-key")
    gem_llm = build_adk_llm(
        profile="earnings",
        provider="gemini",
        request_timeout=30.0,
        settings=settings,
    )
    assert isinstance(gem_llm, BaseLlm)
    assert isinstance(gem_llm, Gemini)
    assert gem_llm.model == earnings_cfg.GEMINI_MODEL
    assert gem_llm.client is not None
    assert gem_llm.client._api_client.api_key == "test-gem-key"
    assert gem_llm.client._api_client._http_options.timeout == 30_000

    monkeypatch.setattr(earnings_cfg, "GEMINI_API_KEY", "")
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        build_adk_llm(profile="earnings", provider="gemini")

    monkeypatch.setattr(earnings_cfg, "GROQ_API_KEY", "")
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        build_adk_llm(profile="earnings", provider="groq")


def test_groq_rate_limiter_admit_oversize_and_update_actual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = GroqRateLimiter(rpm=30, tpm=100)
    monkeypatch.setattr(
        "gotham.infrastructure.llm.rate_limit.time.sleep", lambda s: None
    )
    entry = limiter.acquire(estimated_tokens=500)
    assert entry[1] == 100
    limiter.update_actual(entry, 42)
    assert entry[1] == 42


def test_cached_llm_and_basic_cached_llm(tmp_path: Path) -> None:
    inner = MagicMock()
    inner.invoke.return_value = "answer-1"
    bound = MagicMock()
    bound.invoke.return_value = "tool-answer"
    inner.bind_tools.return_value = bound
    inner.extra_attr = "delegated"

    cache_dir = str(tmp_path / "llm_cache")
    cached = CachedLLM(inner, "deepseek:test", cache_dir)
    assert cached.invoke("hello") == "answer-1"
    assert cached.invoke("hello") == "answer-1"
    assert inner.invoke.call_count == 1
    assert cached.extra_attr == "delegated"
    with pytest.raises(AttributeError):
        _ = cached._nonexistent

    bound_cached = cached.bind_tools(["t1"])
    assert isinstance(bound_cached, CachedLLM)
    assert bound_cached.invoke("call-tool") == "tool-answer"


def test_one_shot_and_chat_builders_preserve_request_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_openai: list[dict[str, Any]] = []
    captured_ollama: list[dict[str, Any]] = []

    class _FakeChatOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            captured_openai.append(kwargs)

        def invoke(self, prompt: Any) -> Any:
            return SimpleNamespace(
                content=f"echo:{prompt}",
                response_metadata={
                    "token_usage": {
                        "prompt_tokens": 5,
                        "completion_tokens": 3,
                        "total_tokens": 8,
                    }
                },
            )

    class _FakeOllama:
        def __init__(self, **kwargs: Any) -> None:
            captured_ollama.append(kwargs)

    from gotham.infrastructure.llm import factory

    monkeypatch.setattr(factory, "OpenAIChat", _FakeChatOpenAI)
    monkeypatch.setattr(factory, "OllamaText", _FakeOllama)
    monkeypatch.setattr(factory, "OllamaChat", _FakeOllama)
    monkeypatch.setattr(filings_cfg, "MODEL_NAME", "deepseek-chat")
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_API_KEY", "test-ds-key")
    monkeypatch.setattr(filings_cfg, "GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(filings_cfg, "LLM_CACHE_ENABLED", False)
    monkeypatch.setattr(earnings_cfg, "DEEPSEEK_API_KEY", "test-ds-key")
    monkeypatch.setattr(earnings_cfg, "GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(earnings_cfg, "LLM_CACHE_ENABLED", False)

    ds_one_shot = build_filings_llm(
        provider="deepseek", format_json=True, max_retries=0
    )
    assert isinstance(ds_one_shot, OpenAIInvokeAdapter)
    assert ds_one_shot.invoke("hi") == "echo:hi"
    assert captured_openai[-1]["params"] == {
        "max_tokens": earnings_cfg.LLM_MAX_OUTPUT_TOKENS,
        "response_format": {"type": "json_object"},
    }
    assert captured_openai[-1]["max_retries"] == 0

    groq_one_shot = build_earnings_llm(provider="groq", format_json=True)
    assert isinstance(groq_one_shot, GroqInvokeAdapter)
    assert groq_one_shot.invoke("hi") == "echo:hi"

    ollama_one_shot = build_earnings_llm(
        provider="ollama", format_json=True, request_timeout=15.0
    )
    assert isinstance(ollama_one_shot, _FakeOllama)
    assert captured_ollama[-1]["format"] == "json"
    assert captured_ollama[-1]["timeout"] == 15.0

    ollama_chat = build_earnings_chat_llm(provider="ollama")
    assert isinstance(ollama_chat, _FakeOllama)

    filings_chat = build_filings_chat_llm(provider="groq", max_retries=1)
    assert isinstance(filings_chat, _FakeChatOpenAI)
    assert captured_openai[-1]["max_retries"] == 1

    # Direct Gemini text adapter path
    fake_response = SimpleNamespace(
        text='{"ok": true}',
        usage_metadata=SimpleNamespace(
            prompt_token_count=10, candidates_token_count=4, total_token_count=14
        ),
    )
    fake_client = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **kw: fake_response)
    )
    monkeypatch.setattr("google.genai.Client", lambda **kw: fake_client)
    monkeypatch.setattr(earnings_cfg, "GEMINI_API_KEY", "test-gem-key")
    gem_one_shot = build_llm(profile="earnings", provider="gemini", format_json=True)
    assert isinstance(gem_one_shot, GeminiInvokeAdapter)
    assert gem_one_shot.invoke("hi") == '{"ok": true}'

    spec = resolve_model_spec(profile="earnings", provider="deepseek")
    assert spec.model_id == earnings_cfg.DEEPSEEK_MODEL
    assert build_chat_llm(profile="earnings", provider="deepseek") is not None


@pytest.mark.parametrize("request_timeout", [None, 12.5])
def test_unknown_earnings_chat_provider_falls_back_to_a_configured_ollama(
    request_timeout: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before C5 an unrecognised earnings provider (e.g. ``openai``) built a
    Ollama chat model with OLLAMA_BASE_URL and OLLAMA_NUM_CTX; C5 passed None for both."""
    captured: list[dict[str, Any]] = []

    class _FakeOllama:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(kwargs)

    from gotham.infrastructure.llm import factory

    monkeypatch.setattr(factory, "OllamaChat", _FakeOllama)
    monkeypatch.setattr(earnings_cfg, "LLM_CACHE_ENABLED", False)
    build_chat_llm(
        profile="earnings", provider="openai", request_timeout=request_timeout
    )
    assert captured == [
        {
            "base_url": earnings_cfg.OLLAMA_BASE_URL,
            "model": earnings_cfg.OLLAMA_MODEL,
            "temperature": 0.0,
            "num_ctx": earnings_cfg.OLLAMA_NUM_CTX,
            "num_predict": earnings_cfg.LLM_MAX_OUTPUT_TOKENS,
        }
    ]
    assert captured[0]["base_url"] and captured[0]["num_ctx"]


def test_unknown_filings_chat_provider_is_rejected() -> None:
    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER 'openai'"):
        build_chat_llm(profile="filings", provider="openai")


@pytest.mark.parametrize(
    "builder,provider,key",
    [
        ("one_shot", "groq", "GROQ_API_KEY"),
        ("one_shot", "deepseek", "DEEPSEEK_API_KEY"),
        ("chat", "groq", "GROQ_API_KEY"),
        ("chat", "deepseek", "DEEPSEEK_API_KEY"),
    ],
)
def test_a_missing_api_key_is_reported(monkeypatch, builder, provider, key):
    monkeypatch.setattr(filings_cfg, key, "")
    monkeypatch.setattr(filings_cfg, "MODEL_NAME", "m")
    build = build_llm if builder == "one_shot" else build_chat_llm
    with pytest.raises(
        ValueError, match=f"LLM_PROVIDER={provider} but {key} is not set"
    ):
        build(profile="filings", provider=provider)


def test_filings_cache_keeps_bind_tools(monkeypatch, tmp_path):
    from gotham.infrastructure.llm.clients import OpenAIChat

    monkeypatch.setattr(filings_cfg, "LLM_CACHE_ENABLED", True)
    monkeypatch.setattr(filings_cfg, "LLM_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(filings_cfg, "MODEL_NAME", "m")
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_API_KEY", "k")
    chat = build_chat_llm(profile="filings", provider="deepseek")
    assert isinstance(chat, CachedLLM) and isinstance(chat._llm, OpenAIChat)


@pytest.mark.parametrize(
    ("value", "cap", "expected"),
    [(2, 3, 2), (9, 3, 3), (-4, 3, 0), ("x", 3, 1), (None, 3, 1), (2, "y", 1)],
)
def test_filings_chat_retries_are_clamped_and_fall_back_to_one(
    monkeypatch: pytest.MonkeyPatch, value: Any, cap: Any, expected: int
) -> None:
    from gotham.infrastructure.config import filings as filings_cfg
    from gotham.infrastructure.llm import factory

    monkeypatch.setattr(filings_cfg, "LLM_CHAT_MAX_RETRIES", value, raising=False)
    monkeypatch.setattr(filings_cfg, "MAX_RETRY_LIMIT", cap, raising=False)
    assert factory._configured_filings_chat_retries() == expected


def test_filings_requests_are_capped_but_earnings_keep_their_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled DeepSeek call held a PLTR filing for minutes at 240s a try."""
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_REQUEST_TIMEOUT", 240.0)
    monkeypatch.setattr(filings_cfg, "FILINGS_LLM_REQUEST_TIMEOUT", 120.0)
    monkeypatch.setattr(earnings_cfg, "DEEPSEEK_REQUEST_TIMEOUT", 240.0)
    spec = resolve_model_spec(profile="filings", provider="deepseek")
    assert spec.timeout_s == 120.0
    # A shorter provider timeout still wins.
    monkeypatch.setattr(filings_cfg, "DEEPSEEK_REQUEST_TIMEOUT", 60.0)
    assert resolve_model_spec(profile="filings", provider="deepseek").timeout_s == 60.0
    # An explicit per-call timeout is honoured as given.
    explicit = resolve_model_spec(
        profile="filings", provider="deepseek", request_timeout=300.0
    )
    assert explicit.timeout_s == 300.0
    earnings = resolve_model_spec(profile="earnings", provider="deepseek")
    assert earnings.timeout_s == 240.0
