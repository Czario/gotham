"""HAR-2 (D-84): Ollama's context window fits the prompts or nothing starts."""

from __future__ import annotations

import pytest

from gotham.domain.errors import ConfigError
from gotham.harness.context.budget import OUTPUT_RESERVE_TOKENS, agent_context_tokens
from gotham.infrastructure.config import earnings as earnings_cfg
from gotham.infrastructure.config import filings as filings_cfg
from gotham.infrastructure.config.settings import Settings
from gotham.infrastructure.llm import factory


def test_default_window_is_large_enough(monkeypatch):
    monkeypatch.delenv("OLLAMA_NUM_CTX", raising=False)
    assert Settings.from_env().ollama_num_ctx == 32768
    assert factory.OLLAMA_MIN_NUM_CTX == 16384


@pytest.mark.parametrize("cfg", [filings_cfg, earnings_cfg])
def test_ollama_below_minimum_is_refused(monkeypatch, cfg):
    monkeypatch.setattr(cfg, "OLLAMA_NUM_CTX", 4096)
    profile = "filings" if cfg is filings_cfg else "earnings"
    with pytest.raises(ConfigError, match="OLLAMA_NUM_CTX=4096"):
        factory.resolve_model_spec(profile=profile, provider="ollama")
    monkeypatch.setattr(cfg, "OLLAMA_NUM_CTX", 16384)
    assert (
        factory.resolve_model_spec(profile=profile, provider="ollama").num_ctx == 16384
    )


def test_other_providers_ignore_the_ollama_window(monkeypatch):
    monkeypatch.setattr(filings_cfg, "OLLAMA_NUM_CTX", 1)
    spec = factory.resolve_model_spec(profile="filings", provider="deepseek")
    assert spec.num_ctx is None


def test_agent_budget_fits_inside_the_ollama_window():
    assert agent_context_tokens("deepseek", 100_000, 32768) == 100_000
    assert (
        agent_context_tokens("ollama", 100_000, 32768) == 32768 - OUTPUT_RESERVE_TOKENS
    )
    assert agent_context_tokens("OLLAMA", 8000, 32768) == 8000
