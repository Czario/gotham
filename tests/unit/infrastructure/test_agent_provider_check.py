"""HAR-16 (D-93): a provider that cannot run the agent loops fails loudly."""

from __future__ import annotations

import pytest

from gotham.domain.errors import ConfigError
from gotham.infrastructure.config import earnings as earnings_cfg
from gotham.infrastructure.config import filings as filings_cfg
from gotham.infrastructure.llm import factory


@pytest.mark.parametrize("profile", ["filings", "earnings"])
def test_gemini_cannot_build_a_tool_calling_chat(profile):
    with pytest.raises(ConfigError, match="gemini"):
        factory.build_chat_llm(profile=profile, provider="gemini")


@pytest.mark.parametrize("provider", ["deepseek", "groq", "ollama", "OLLAMA"])
def test_require_agent_provider_accepts_tool_calling_providers(monkeypatch, provider):
    monkeypatch.setattr(filings_cfg, "LLM_PROVIDER", provider)
    assert factory.require_agent_provider("filings") == provider.lower()


def test_require_agent_provider_refuses_gemini_at_startup(monkeypatch):
    monkeypatch.setattr(earnings_cfg, "LLM_PROVIDER", "gemini")
    with pytest.raises(ConfigError, match="LLM_PROVIDER=gemini"):
        factory.require_agent_provider("earnings")


def test_composition_checks_both_profiles(monkeypatch):
    from gotham.interface import composition

    monkeypatch.setattr(filings_cfg, "LLM_PROVIDER", "deepseek")
    monkeypatch.setattr(earnings_cfg, "LLM_PROVIDER", "gemini")
    composition.check_agent_provider("filings")
    with pytest.raises(ConfigError):
        composition.check_agent_provider("earnings")


def test_config_errors_stop_the_hierarchy_step_instead_of_degrading():
    from gotham.application.filings.steps.hierarchy import FATAL_ERRORS

    assert ConfigError in FATAL_ERRORS
