"""LLM client wiring — retry policy and the dev response cache.

The hierarchy agent is authoritative, so an unretried provider timeout blocks
the whole filing: the retry count actually reaching the OpenAI client is a
correctness property, not a tuning detail.
"""

from __future__ import annotations

import pytest

from gotham.infrastructure.config import filings as config
from gotham.infrastructure.llm.factory import (
    build_filings_chat_llm as build_chat_llm,
)


def _client_settings(chat) -> dict:
    return {
        "max_retries": chat.client.max_retries,
        "timeout": chat.client.timeout,
        "model": chat.model,
    }


def _openai_kwargs(monkeypatch, **overrides) -> dict:
    """The settings ``build_chat_llm`` gives the OpenAI client."""
    monkeypatch.setattr(config, "MODEL_NAME", "test-deepseek-model")
    for key, value in overrides.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_CACHE_ENABLED", False)
    return _client_settings(build_chat_llm(provider="deepseek"))


def test_chat_model_retries_once_by_default(monkeypatch):
    """A transient timeout must not cost the filing (see failure policy)."""
    assert config.LLM_CHAT_MAX_RETRIES >= 1
    assert _openai_kwargs(monkeypatch)["max_retries"] >= 1


def test_chat_model_retries_are_configurable(monkeypatch):
    assert _openai_kwargs(monkeypatch, LLM_CHAT_MAX_RETRIES=0)["max_retries"] == 0
    assert _openai_kwargs(monkeypatch, LLM_CHAT_MAX_RETRIES=2)["max_retries"] == 2


def test_retries_are_read_at_call_time(monkeypatch):
    """Not bound at import: the value must be picked up per call."""
    assert _openai_kwargs(monkeypatch, LLM_CHAT_MAX_RETRIES=0)["max_retries"] == 0
    assert _openai_kwargs(monkeypatch, LLM_CHAT_MAX_RETRIES=3)["max_retries"] == 3


def test_retries_are_not_left_at_the_library_default(monkeypatch):
    """The SDK defaults to 2, which lets a hung call ride out timeout x 3."""
    assert _openai_kwargs(monkeypatch, LLM_CHAT_MAX_RETRIES=1)["max_retries"] != 2


def test_timeout_is_still_bounded(monkeypatch):
    """Worst case must stay bounded: (attempts) x timeout, not unbounded."""
    kwargs = _openai_kwargs(monkeypatch, LLM_CHAT_MAX_RETRIES=1)
    attempts = kwargs["max_retries"] + 1
    assert attempts <= 2, "more than one retry makes a stall too expensive"
    # Filings requests are capped at 120 s whatever the provider allows
    # (DeepSeek 240 s), so a stall costs at most 4 minutes (D-165).
    assert kwargs["timeout"] == pytest.approx(120.0)
    assert attempts * kwargs["timeout"] <= 240.0


def test_env_var_feeds_the_default(monkeypatch):
    """The env var is the operator-facing knob for this value."""
    import importlib

    monkeypatch.setenv("LLM_CHAT_MAX_RETRIES", "2")
    reloaded = importlib.reload(config)
    try:
        assert reloaded.LLM_CHAT_MAX_RETRIES == 2
    finally:
        monkeypatch.delenv("LLM_CHAT_MAX_RETRIES", raising=False)
        importlib.reload(config)


def test_explicit_max_retries_argument_wins(monkeypatch):
    monkeypatch.setenv("LLM_CHAT_MAX_RETRIES", "1")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(config, "MODEL_NAME", "test-deepseek-model")
    monkeypatch.setattr(config, "LLM_CACHE_ENABLED", False)
    chat = build_chat_llm(provider="deepseek", max_retries=0)
    assert _client_settings(chat)["max_retries"] == 0


def test_chat_model_uses_configured_model(monkeypatch):
    kwargs = _openai_kwargs(monkeypatch, MODEL_NAME="custom-deepseek-model")
    assert kwargs["model"] == "custom-deepseek-model"


def test_chat_model_requires_configured_model(monkeypatch):
    monkeypatch.setattr(config, "MODEL_NAME", "")
    with pytest.raises(ValueError, match="MODEL_NAME must be set"):
        build_chat_llm(provider="deepseek")
