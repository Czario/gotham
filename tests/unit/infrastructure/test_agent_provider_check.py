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


# ── D-227: .env decides every provider, model and address ───────────────────


@pytest.mark.parametrize("provider", ["", "openai", "typo"])
def test_a_missing_or_unknown_provider_stops_the_worker(monkeypatch, provider):
    monkeypatch.setattr(earnings_cfg, "LLM_PROVIDER", provider)
    with pytest.raises(ConfigError, match="LLM_PROVIDER"):
        factory.require_agent_provider("earnings")


@pytest.mark.parametrize("step", ["PERIOD", "INDEX"])
def test_a_step_can_be_switched_by_env(monkeypatch, step):
    monkeypatch.setattr(earnings_cfg, f"{step}_LLM_PROVIDER", "ollama")
    monkeypatch.setattr(earnings_cfg, f"{step}_LLM_MODEL", "granite4.2:3b")
    monkeypatch.setattr(earnings_cfg, "OLLAMA_BASE_URL", "http://127.0.0.1:9")
    assert factory.require_agent_provider("earnings") == "deepseek"
    monkeypatch.setattr(earnings_cfg, "OLLAMA_BASE_URL", "")
    with pytest.raises(ConfigError, match="OLLAMA_BASE_URL must be set"):
        factory.require_agent_provider("earnings")


@pytest.mark.parametrize("step", ["PERIOD", "INDEX"])
@pytest.mark.parametrize("values", [("ollama", ""), ("", "granite4.2:3b")])
def test_a_half_configured_step_is_refused(monkeypatch, step, values):
    monkeypatch.setattr(earnings_cfg, f"{step}_LLM_PROVIDER", values[0])
    monkeypatch.setattr(earnings_cfg, f"{step}_LLM_MODEL", values[1])
    with pytest.raises(ConfigError, match=f"set both {step}_LLM_PROVIDER"):
        factory.require_agent_provider("earnings")


def test_ollama_has_no_built_in_address(monkeypatch):
    from gotham.infrastructure.config.settings import Settings

    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    assert Settings.from_env().ollama_base_url == ""


def test_the_loop_reports_the_provider_it_calls(monkeypatch):
    from types import SimpleNamespace

    from gotham.harness.loop import earnings_loop

    lines: list[str] = []
    monkeypatch.setattr(earnings_loop, "report_call", lines.append)
    policy = earnings_loop.EarningsLoopPolicy(
        ticker="MU",
        finalize_name="f",
        finalize_description="d",
        parse_final_result=lambda s: None,
        recovery_regex=earnings_loop.LastJsonObject(),
        provider="ollama",
    )
    policy.prepare_messages(SimpleNamespace(step=1), [])  # type: ignore[arg-type]
    assert lines == ["  [llm]  agent step 1  → calling llm  (ollama)"]


def test_a_missing_model_stops_the_worker(monkeypatch):
    monkeypatch.setattr(earnings_cfg, "DEEPSEEK_MODEL", "")
    with pytest.raises(ConfigError, match="MODEL_NAME .* must be set in .env"):
        factory.require_agent_provider("earnings")


def test_a_spec_without_a_provider_is_refused(monkeypatch):
    monkeypatch.setattr(earnings_cfg, "LLM_PROVIDER", "")
    with pytest.raises(ValueError, match="LLM_PROVIDER must be set"):
        factory.resolve_model_spec(profile="earnings")
