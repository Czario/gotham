"""Pin resolved configuration per profile/role/env for C1 ``Settings``."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from gotham.infrastructure.config.settings import Settings, env_bool


class TestEnvBool:
    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "Yes", "on", "ON"])
    def test_truthy_values(self, monkeypatch, raw: str) -> None:
        monkeypatch.setenv("TEST_FLAG", raw)
        assert env_bool("TEST_FLAG", default=False) is True

    @pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "No", "off", "OFF"])
    def test_falsy_values(self, monkeypatch, raw: str) -> None:
        monkeypatch.setenv("TEST_FLAG", raw)
        assert env_bool("TEST_FLAG", default=True) is False

    def test_unset_and_empty_use_default(self, monkeypatch) -> None:
        monkeypatch.delenv("TEST_FLAG", raising=False)
        assert env_bool("TEST_FLAG", default=True) is True
        assert env_bool("TEST_FLAG", default=False) is False

        monkeypatch.setenv("TEST_FLAG", "")
        assert env_bool("TEST_FLAG", default=True) is False
        assert env_bool("TEST_FLAG", default=False) is False

    def test_strict_validation_rejects_unknown_value(self, monkeypatch) -> None:
        monkeypatch.setenv("MEMORY_ENABLED", "maybe")
        with pytest.raises(ValueError, match="MEMORY_ENABLED"):
            env_bool("MEMORY_ENABLED", default=False, strict=True)


class TestSettingsProfiles:
    def test_filings_profile_defaults(self, monkeypatch) -> None:
        for k in (
            "LLM_PROVIDER",
            "DEEPSEEK_REQUEST_TIMEOUT",
            "STRICT_ACCURACY",
            "AGENT_MAX_STEPS",
            "MEMORY_ENABLED",
            "MODEL_NAME",
            "HIERARCHY_MODEL",
            "GUIDANCE_MODEL",
            "DEEPSEEK_API_KEY",
            "GROQ_API_KEY",
            "GEMINI_API_KEY",
        ):
            monkeypatch.delenv(k, raising=False)

        s = Settings.from_env(profile="filings")
        assert s.llm_provider == "deepseek"
        assert s.deepseek_request_timeout == 240.0
        assert s.strict_accuracy is False
        assert s.agent_max_steps == 8
        assert s.memory_enabled is False
        assert s.llm_chat_max_retries == 1
        assert s.node_max_retries == 3
        assert s.agent_max_retries == 3
        assert s.agent_mode == "strict"

    def test_earnings_profile_defaults(self, monkeypatch) -> None:
        for k in (
            "LLM_PROVIDER",
            "DEEPSEEK_REQUEST_TIMEOUT",
            "STRICT_ACCURACY",
            "EARNINGS_AGENT_MAX_STEPS",
            "MEMORY_ENABLED",
            "MODEL_NAME",
            "DEEPSEEK_MODEL",
            "GROQ_MODEL",
            "GEMINI_MODEL",
            "OLLAMA_MODEL",
            "NORMALIZE_DB_NAME",
            "DATABASE_NAME",
        ):
            monkeypatch.delenv(k, raising=False)

        s = Settings.from_env(profile="earnings")
        assert s.llm_provider == "deepseek"
        assert s.deepseek_request_timeout == 120.0
        assert s.strict_accuracy is True
        assert s.agent_max_steps == 30
        assert s.memory_enabled is False
        assert s.deepseek_model == "deepseek-chat"
        assert s.groq_model == "openai/gpt-oss-120b"
        assert s.gemini_model == "gemini-2.5-flash"
        assert s.ollama_model == "llama3.1:8b"
        assert s.mongodb_db == "earnings_db"
        assert s.normalize_db_name == "normalize_data"

    def test_secrets_are_secret_str_and_never_leak_in_repr(self, monkeypatch) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
        monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
        monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

        s = Settings.from_env(profile="filings")
        assert isinstance(s.deepseek_api_key, SecretStr)
        assert isinstance(s.groq_api_key, SecretStr)
        assert isinstance(s.gemini_api_key, SecretStr)
        assert s.deepseek_api_key.get_secret_value() == "test-deepseek-key"
        assert s.groq_api_key.get_secret_value() == "test-groq-key"
        assert s.gemini_api_key.get_secret_value() == "test-gemini-key"

        rendered = f"{s!r} {s}"
        assert "test-deepseek-key" not in rendered
        assert "test-groq-key" not in rendered
        assert "test-gemini-key" not in rendered

    def test_role_model_resolution_filings(self, monkeypatch) -> None:
        monkeypatch.setenv("MODEL_NAME", "deepseek-chat")
        monkeypatch.setenv("HIERARCHY_MODEL", "deepseek-reasoner")
        monkeypatch.setenv("GUIDANCE_MODEL", "deepseek-guidance")

        s = Settings.from_env(profile="filings")
        assert s.get_model_name("deepseek") == "deepseek-chat"
        assert s.get_model_name("deepseek", role="hierarchy") == "deepseek-reasoner"
        assert s.get_model_name("deepseek", role="review") == "deepseek-reasoner"
        assert s.get_model_name("deepseek", role="html_extract") == "deepseek-reasoner"
        assert s.get_model_name("deepseek", role="guidance") == "deepseek-guidance"

        with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER"):
            s.get_model_name("unknown")

    def test_operational_env_settings(self, monkeypatch) -> None:
        monkeypatch.setenv("SEC_HTML_DOWNLOAD_PATH", "/tmp/sec_html")
        monkeypatch.setenv("SEC_NO_DOWNLOAD_HTML", "1")
        monkeypatch.setenv("SIXK_REPORT_BODY_MIN_KB", "25")
        monkeypatch.setenv("EDGAR_RATE_LIMIT", "5.5")
        monkeypatch.setenv("AGENT_STATE_DIR", "/tmp/state")
        monkeypatch.setenv("AGENT_AUDIT_LOG", "/tmp/audit.jsonl")
        monkeypatch.setenv("AGENT_SESSION_FILE", "/tmp/session.jsonl")

        s = Settings.from_env(profile="filings")
        assert s.sec_html_download_path == "/tmp/sec_html"
        assert s.sec_no_download_html is True
        assert s.sixk_report_body_min_kb == 25
        assert s.edgar_rate_limit == 5.5
        assert s.agent_state_dir == "/tmp/state"
        assert s.agent_audit_log == "/tmp/audit.jsonl"
        assert s.agent_session_file == "/tmp/session.jsonl"

    def test_mda_respects_sec_no_download_html_env(self, monkeypatch) -> None:
        from gotham.infrastructure.documents.mda import find_local_html

        monkeypatch.delenv("SEC_HTML_DOWNLOAD_PATH", raising=False)
        monkeypatch.setenv("SEC_NO_DOWNLOAD_HTML", "1")
        assert find_local_html("0000320193-24-000123", ticker="AAPL") is None
