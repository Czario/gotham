"""Filings-agent configuration (backed by ``gotham.infrastructure.config.settings``).

Every module-level constant is populated from ``Settings.from_env(profile="filings")``
after loading the repo-root ``.env`` so all existing callers keep identical defaults.
"""

from __future__ import annotations

from dotenv import load_dotenv

from gotham.infrastructure.config.settings import MAX_RETRY_LIMIT, Settings

load_dotenv()

_S = Settings.from_env(profile="filings")

# ── MongoDB ────────────────────────────────────────────────────────────────
MONGODB_URI: str = _S.mongodb_uri
DATABASE_NAME: str = _S.database_name

# ── LLM provider selector ──────────────────────────────────────────────────
LLM_PROVIDER: str = _S.llm_provider

# ── Ollama ─────────────────────────────────────────────────────────────────
OLLAMA_BASE_URL: str = _S.ollama_base_url
OLLAMA_NUM_CTX: int = _S.ollama_num_ctx
LLM_CONTEXT_TOKENS: int = _S.llm_context_tokens
LLM_MAX_OUTPUT_TOKENS: int = _S.llm_max_output_tokens

# ── DeepSeek ───────────────────────────────────────────────────────────────
DEEPSEEK_API_KEY: str = _S.deepseek_api_key.get_secret_value()
DEEPSEEK_BASE_URL: str = _S.deepseek_base_url
DEEPSEEK_REQUEST_TIMEOUT: float = _S.deepseek_request_timeout
DEEPSEEK_THINKING: str = _S.deepseek_thinking
DEEPSEEK_REASONING_EFFORT: str = _S.deepseek_reasoning_effort

# ── Groq ───────────────────────────────────────────────────────────────────
GROQ_API_KEY: str = _S.groq_api_key.get_secret_value()
GROQ_BASE_URL: str = _S.groq_base_url
GROQ_REQUEST_TIMEOUT: float = _S.groq_request_timeout
GROQ_RPM: int = _S.groq_rpm
GROQ_TPM: int = _S.groq_tpm

# ── Google Gemini ──────────────────────────────────────────────────────────
GEMINI_API_KEY: str = _S.gemini_api_key.get_secret_value()
GEMINI_REQUEST_TIMEOUT: float = _S.gemini_request_timeout
MODEL_NAME: str = _S.model_name
HIERARCHY_MODEL: str = _S.hierarchy_model
GUIDANCE_MODEL: str = _S.guidance_model


def get_model_name(provider: str, role: str | None = None) -> str:
    """Return the explicitly configured model name for the selected provider and optional role."""
    if provider not in {"deepseek", "groq", "gemini", "ollama"}:
        raise ValueError(f"Unsupported LLM_PROVIDER {provider!r}")
    # Role models name a hosted model; a local Ollama run uses MODEL_NAME for
    # every role, so switching LLM_PROVIDER to ollama needs no other env change.
    if provider == "ollama":
        role = None
    if role in ("hierarchy", "review", "html_extract") and HIERARCHY_MODEL:
        return HIERARCHY_MODEL
    if role == "guidance" and GUIDANCE_MODEL:
        return GUIDANCE_MODEL
    if not MODEL_NAME:
        raise ValueError(
            "MODEL_NAME must be set in the project .env (or process environment) "
            f"when LLM_PROVIDER={provider!r}"
        )
    return MODEL_NAME


# ── Retries & caps ─────────────────────────────────────────────────────────
LLM_CHAT_MAX_RETRIES: int = _S.llm_chat_max_retries
FILINGS_LLM_REQUEST_TIMEOUT: float = _S.filings_llm_request_timeout
LLM_WAIT_LOG_SECONDS: float = _S.llm_wait_log_seconds
AGENT_MAX_RETRIES: int = _S.agent_max_retries
AGENT_MAX_STEPS: int = _S.agent_max_steps

# ── Dev LLM response cache ─────────────────────────────────────────────────
LLM_CACHE_ENABLED: bool = _S.llm_cache_enabled
LLM_CACHE_DIR: str = _S.llm_cache_dir

# ── Save gate & validation behaviour ───────────────────────────────────────
STRICT_ACCURACY: bool = _S.strict_accuracy
SAVE_UNVERIFIED_VALUES: bool = _S.save_unverified_values
AGENT_DECISION_ENABLED: bool = _S.agent_decision_enabled

# ── Forward-looking MD&A guidance ──────────────────────────────────────────
GUIDANCE_ENABLED: bool = _S.guidance_enabled
GUIDANCE_LLM_ENABLED: bool = _S.guidance_llm_enabled
GUIDANCE_MAX_RECORDS: int = _S.guidance_max_records
GUIDANCE_MAX_CHARS: int = _S.guidance_max_chars

# ── Advisory long-term memory & audit/session ──────────────────────────────
PROMPT_HISTORY_PERIODS: int = _S.prompt_history_periods
AGENT_AUDIT_ENABLED: bool = _S.agent_audit_enabled

__all__ = [
    "AGENT_AUDIT_ENABLED",
    "AGENT_DECISION_ENABLED",
    "AGENT_MAX_RETRIES",
    "AGENT_MAX_STEPS",
    "DATABASE_NAME",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_REASONING_EFFORT",
    "DEEPSEEK_REQUEST_TIMEOUT",
    "DEEPSEEK_THINKING",
    "GEMINI_API_KEY",
    "GEMINI_REQUEST_TIMEOUT",
    "GROQ_API_KEY",
    "GROQ_BASE_URL",
    "GROQ_REQUEST_TIMEOUT",
    "GROQ_RPM",
    "GROQ_TPM",
    "GUIDANCE_ENABLED",
    "GUIDANCE_LLM_ENABLED",
    "GUIDANCE_MAX_CHARS",
    "GUIDANCE_MAX_RECORDS",
    "GUIDANCE_MODEL",
    "HIERARCHY_MODEL",
    "LLM_CACHE_DIR",
    "LLM_CACHE_ENABLED",
    "LLM_CHAT_MAX_RETRIES",
    "FILINGS_LLM_REQUEST_TIMEOUT",
    "LLM_WAIT_LOG_SECONDS",
    "LLM_PROVIDER",
    "MAX_RETRY_LIMIT",
    "MODEL_NAME",
    "MONGODB_URI",
    "OLLAMA_BASE_URL",
    "OLLAMA_NUM_CTX",
    "LLM_CONTEXT_TOKENS",
    "LLM_MAX_OUTPUT_TOKENS",
    "PROMPT_HISTORY_PERIODS",
    "STRICT_ACCURACY",
    "SAVE_UNVERIFIED_VALUES",
    "get_model_name",
]
