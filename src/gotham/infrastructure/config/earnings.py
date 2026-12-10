"""Earnings-agent configuration (backed by ``gotham.infrastructure.config.settings``).

Every module-level constant is populated from ``Settings.from_env(profile="earnings")``
after loading the repo-root ``.env`` so all existing callers keep identical defaults.
"""

from __future__ import annotations

from dotenv import load_dotenv

from gotham.infrastructure.config.settings import Settings

load_dotenv()

_S = Settings.from_env(profile="earnings")

_MODEL_NAME: str = _S.model_name

OLLAMA_BASE_URL: str = _S.ollama_base_url
OLLAMA_MODEL: str = _S.ollama_model
OLLAMA_NUM_CTX: int = _S.ollama_num_ctx
LLM_CONTEXT_TOKENS: int = _S.llm_context_tokens
LLM_MAX_OUTPUT_TOKENS: int = _S.llm_max_output_tokens

LLM_PROVIDER: str = _S.llm_provider

GROQ_API_KEY: str = _S.groq_api_key.get_secret_value()
GROQ_MODEL: str = _S.groq_model
GROQ_BASE_URL: str = _S.groq_base_url
GROQ_REQUEST_TIMEOUT: float = _S.groq_request_timeout
GROQ_RPM: int = _S.groq_rpm
GROQ_TPM: int = _S.groq_tpm

DEEPSEEK_API_KEY: str = _S.deepseek_api_key.get_secret_value()
DEEPSEEK_MODEL: str = _S.deepseek_model
DEEPSEEK_BASE_URL: str = _S.deepseek_base_url
DEEPSEEK_REQUEST_TIMEOUT: float = _S.deepseek_request_timeout

INDEX_LLM_PROVIDER: str = _S.index_llm_provider
INDEX_LLM_MODEL: str = _S.index_llm_model
PERIOD_LLM_PROVIDER: str = _S.period_llm_provider
PERIOD_LLM_MODEL: str = _S.period_llm_model

GEMINI_API_KEY: str = _S.gemini_api_key.get_secret_value()
GEMINI_MODEL: str = _S.gemini_model
GEMINI_REQUEST_TIMEOUT: float = _S.gemini_request_timeout

MONGODB_URI: str = _S.mongodb_uri
MONGODB_DB: str = _S.mongodb_db
NORMALIZE_DB_NAME: str = _S.normalize_db_name
MONGODB_COLLECTION: str = _S.mongodb_collection

REDIS_URL: str = _S.redis_url
REDIS_QUEUE_NAME: str = _S.redis_queue_name

HTTP_TIMEOUT: int = _S.http_timeout
DOCUMENT_FETCH_ALLOWED_HOSTS: tuple[str, ...] = _S.document_fetch_allowed_hosts
DOCUMENT_FETCH_MAX_BYTES: int = _S.document_fetch_max_bytes
EXTRACTION_MAX_CHARS: int = _S.extraction_max_chars
TARGET_STATEMENTS_RAW: str = _S.target_statements_raw
TARGET_STATEMENTS: list[str] = list(_S.target_statements)
DEACCUMULATE_YTD_CASHFLOW: bool = _S.deaccumulate_ytd_cashflow
FETCH_EXHIBIT_MAX_CHARS: int = _S.fetch_exhibit_max_chars
FETCH_TOTAL_MAX_CHARS: int = _S.fetch_total_max_chars
STRICT_ACCURACY: bool = _S.strict_accuracy
LLM_CACHE_ENABLED: bool = _S.llm_cache_enabled
LLM_CACHE_DIR: str = _S.llm_cache_dir
AGENT_MAX_STEPS: int = _S.agent_max_steps
MEMORY_ENABLED: bool = _S.memory_enabled
PROMPT_HISTORY_PERIODS: int = _S.prompt_history_periods
RUN_LOGS_ENABLED: bool = _S.run_logs_enabled
RUN_LOGS_DIR: str = _S.run_logs_dir
CALCULATE_Q4_AFTER_ANNUAL: bool = _S.calculate_q4_after_annual
Q4_ALLOW_INCOMPLETE: bool = _S.q4_allow_incomplete
GUIDANCE_ENABLED: bool = _S.guidance_enabled
GUIDANCE_MAX_RECORDS: int = _S.guidance_max_records
