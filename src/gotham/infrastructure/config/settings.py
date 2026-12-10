"""Unified typed configuration for Gotham (Stage 4, C1).

Replaces ad-hoc ``os.getenv`` and boolean-parsing idioms across the codebase.
Per-pipeline default differences (``profile="filings"`` vs
``profile="earnings"``) are preserved explicitly so behavior is unchanged.
Secrets are stored as ``pydantic.SecretStr`` so they never appear in ``repr``
or logs.
"""

from __future__ import annotations

import os
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, SecretStr

from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT
from gotham.harness.tracing.redaction import register_secret

Profile = Literal["filings", "earnings"]

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_VALID_BOOLS = _TRUTHY | _FALSY
MAX_RETRY_LIMIT: int = 3


def env_bool(
    name: str,
    *,
    default: bool,
    strict: bool = False,
    empty_is_false: bool = True,
) -> bool:
    """Parse a boolean environment variable consistently.

    - Unset → *default* (or ``False`` if *default* is False).
    - Empty string → ``False`` when *empty_is_false* is True (matches legacy
      ``not in {"0", "false", "no", "off", ""}``), else *default*.
    - When *strict* is True, any value outside ``{0,1,true,false,yes,no,on,off}``
      raises ``ValueError`` (preserving ``earnings.MEMORY_ENABLED`` fail-fast).
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned == "":
        if strict:
            return default
        return False if empty_is_false else default
    if strict and cleaned not in _VALID_BOOLS:
        raise ValueError(f"{name} must be one of {sorted(_VALID_BOOLS)!r}; got {raw!r}")
    if default:
        return cleaned not in _FALSY
    return cleaned in _TRUTHY


def env_str(name: str, default: str = "") -> str:
    """Read a string environment variable with a default."""
    return os.getenv(name, default)


def parse_llm_prices(raw: str) -> dict[str, tuple[float, float, float]]:
    """Parse ``LLM_PRICES``: ``model=in:out[:cached_in]`` entries, comma-separated,
    in USD per million tokens. Cached input defaults to the input price.
    No prices ship with the code; unpriced models record ``cost_usd=None``."""
    prices: dict[str, tuple[float, float, float]] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            model, rest = entry.split("=", 1)
            parts = [float(p) for p in rest.split(":")]
            if len(parts) not in (2, 3):
                raise ValueError(entry)
        except ValueError:
            raise ValueError(
                f"LLM_PRICES entry {entry!r} must be model=in:out[:cached_in]"
            ) from None
        inp, out = parts[0], parts[1]
        prices[model.strip()] = (inp, out, parts[2] if len(parts) == 3 else inp)
    return prices


def llm_prices() -> dict[str, tuple[float, float, float]]:
    """``LLM_PRICES`` parsed (read on each call; OBS-1, D-80)."""
    return parse_llm_prices(os.getenv("LLM_PRICES", ""))


def require_chromium_sandbox() -> bool:
    """``REQUIRE_CHROMIUM_SANDBOX`` (default on), read on each call.

    On: rendering untrusted filing HTML never falls back to a Chromium without
    its OS sandbox, and the startup probe aborts when the sandbox cannot start
    (SH-2, D-78). ``0``/``false``/``no``/``off`` restores the old fallback.
    """
    return env_bool("REQUIRE_CHROMIUM_SANDBOX", default=True, empty_is_false=False)


def sec_user_agent() -> Optional[str]:
    """``SEC_USER_AGENT`` as set, or ``None`` when unset (read on each call).

    Callers that had their own fallback keep it: some use it only when the
    variable is unset, others also when it is empty (C12b, D-68).
    """
    return os.getenv("SEC_USER_AGENT")


def sec_rate_limit() -> float:
    """Requests per second for ALL SEC requests in a process (KB-27, D-131).

    ``EDGAR_RATE_LIMIT`` (kept as the name for the one shared bucket), default
    8; a blank, invalid or non-positive value falls back to 8. SEC asks for at
    most 10 req/s per User-Agent.
    """
    try:
        rate = float((os.getenv("EDGAR_RATE_LIMIT") or "").strip() or 8.0)
    except ValueError:
        return 8.0
    return rate if rate > 0 else 8.0


def sec_user_agent_or(default: str = DEFAULT_SEC_USER_AGENT) -> str:
    """The User-Agent for a request to SEC (KB-23, D-115).

    ``SEC_USER_AGENT`` when set and not blank, else the caller's *default*
    (:data:`DEFAULT_SEC_USER_AGENT` unless a caller passes one). Read on
    each call.
    """
    return (os.getenv("SEC_USER_AGENT") or "").strip() or default


class Settings(BaseModel):
    """Typed application settings loaded from process environment variables."""

    model_config = ConfigDict(frozen=True)

    profile: Profile = "filings"

    # ── MongoDB / Redis ────────────────────────────────────────────────────
    mongodb_uri: str = "mongodb://localhost:27017"
    database_name: str = "normalize_data"
    mongodb_db: str = "earnings_db"
    normalize_db_name: str = "normalize_data"
    mongodb_collection: str = "earnings"
    redis_url: str = "redis://localhost:6379/0"
    redis_queue_name: str = "sec:filings"

    # ── LLM providers & secrets ────────────────────────────────────────────
    llm_provider: str = ""
    model_name: str = ""
    hierarchy_model: str = ""
    guidance_model: str = ""

    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_model: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_request_timeout: float = 240.0
    deepseek_thinking: str = ""
    deepseek_reasoning_effort: str = ""

    groq_api_key: SecretStr = SecretStr("")
    groq_model: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_request_timeout: float = 60.0
    groq_rpm: int = 30
    groq_tpm: int = 12000

    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = ""
    gemini_request_timeout: float = 120.0

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = ""
    ollama_num_ctx: int = 32768  # HAR-2 (D-84): was 4096, smaller than the prompts
    # HAR-1 (D-83): estimated request size above which agent loops compact
    llm_context_tokens: int = 100_000
    llm_max_output_tokens: int = 8192
    # HAR-6 (D-86): per-job limits in the workers (0 = off)
    job_deadline_s: int = 3600
    job_max_tokens: int = 0
    job_max_cost_usd: float = 0.0
    # OBS-5 (D-108): OpenTelemetry spans to a JSON-lines file, off by default
    otel_tracing: bool = False
    otel_traces_file: str = ".filings_agent/traces.jsonl"

    index_llm_provider: str = ""
    index_llm_model: str = ""
    period_llm_provider: str = ""
    period_llm_model: str = ""

    # ── Retries, loop caps, cache ──────────────────────────────────────────
    llm_chat_max_retries: int = 1
    # Longest one filings-agent LLM request may wait (any provider). Real
    # calls take 1.6s at the median and 107s at most; a stalled one held a
    # filing for minutes at the provider's 240s timeout (D-165).
    filings_llm_request_timeout: float = 120.0
    # Log "still waiting" this often while an agent's LLM call is open.
    llm_wait_log_seconds: float = 30.0
    agent_max_retries: int = 3
    agent_max_steps: int = 8
    llm_cache_enabled: bool = False
    llm_cache_dir: str = ".llm_cache"

    # ── Pipeline flags ─────────────────────────────────────────────────────
    strict_accuracy: bool = False
    # D-170: a value the SEC gate cannot verify is still saved, marked unverified
    save_unverified_values: bool = True
    agent_decision_enabled: bool = False
    guidance_enabled: bool = True
    guidance_llm_enabled: bool = True
    guidance_max_records: int = 15
    guidance_max_chars: int = 200000
    memory_enabled: bool = False
    prompt_history_periods: int = 3

    # ── Earnings-specific settings ─────────────────────────────────────────
    http_timeout: int = 30
    # SEC-2 (D-72): documents fetched from URLs. Empty = any public host.
    document_fetch_allowed_hosts: tuple[str, ...] = ()
    document_fetch_max_bytes: int = 50_000_000
    extraction_max_chars: int = 3000000
    target_statements_raw: str = "income,balancesheet,cashflow"
    target_statements: tuple[str, ...] = ("income", "balancesheet", "cashflow")
    deaccumulate_ytd_cashflow: bool = True
    fetch_exhibit_max_chars: int = 3000000
    fetch_total_max_chars: int = 4000000
    run_logs_enabled: bool = True
    run_logs_dir: str = "logs"
    calculate_q4_after_annual: bool = True
    q4_allow_incomplete: bool = False

    # ── SEC / documents / observability ────────────────────────────────────
    sec_user_agent: str = ""
    sec_html_download_path: Optional[str] = None
    sec_no_download_html: bool = False
    sixk_report_body_min_kb: int = 512
    edgar_rate_limit: float = 8.0
    agent_audit_enabled: bool = True
    agent_audit_log: Optional[str] = None
    agent_state_dir: str = ".filings_agent"
    agent_session_file: Optional[str] = None

    def get_model_name(self, provider: str, role: str | None = None) -> str:
        """Return the configured model name for *provider* and optional *role*."""
        if provider not in {"deepseek", "groq", "gemini", "ollama"}:
            raise ValueError(f"Unsupported LLM_PROVIDER {provider!r}")
        # Role models name a hosted model; a local Ollama run uses MODEL_NAME for
        # every role, so switching LLM_PROVIDER to ollama needs no other env change.
        if provider == "ollama":
            role = None
        if role in ("hierarchy", "review", "html_extract") and self.hierarchy_model:
            return self.hierarchy_model
        if role == "guidance" and self.guidance_model:
            return self.guidance_model
        if not self.model_name:
            raise ValueError(
                "MODEL_NAME must be set in the project .env (or process environment) "
                f"when LLM_PROVIDER={provider!r}"
            )
        return self.model_name

    @classmethod
    def from_env(cls, *, profile: Profile = "filings") -> Settings:
        """Build a typed ``Settings`` snapshot from the current process environment."""
        is_earnings = profile == "earnings"
        model_name = os.getenv("MODEL_NAME", "").strip()

        target_raw = os.getenv("TARGET_STATEMENTS", "income,balancesheet,cashflow")
        target_list = tuple(
            s.strip().lower() for s in target_raw.split(",") if s.strip()
        ) or ("income",)

        deepseek_timeout_default = "120" if is_earnings else "240"
        if is_earnings:
            agent_max_steps = max(1, int(os.getenv("EARNINGS_AGENT_MAX_STEPS", "30")))
        else:
            agent_max_steps = min(10, max(1, int(os.getenv("AGENT_MAX_STEPS", "8"))))

        settings = cls(
            profile=profile,
            mongodb_uri=os.getenv("MONGODB_URI", "mongodb://localhost:27017"),
            database_name=os.getenv("DATABASE_NAME", "normalize_data"),
            mongodb_db=os.getenv("MONGODB_DB", "earnings_db"),
            normalize_db_name=(
                os.getenv("NORMALIZE_DB_NAME")
                or os.getenv("DATABASE_NAME")
                or "normalize_data"
            ),
            mongodb_collection=os.getenv("MONGODB_COLLECTION", "earnings"),
            redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            redis_queue_name=os.getenv("REDIS_QUEUE_NAME", "sec:filings"),
            llm_provider=os.getenv("LLM_PROVIDER", "").strip().lower(),
            model_name=model_name,
            hierarchy_model=os.getenv("HIERARCHY_MODEL", "").strip(),
            guidance_model=os.getenv("GUIDANCE_MODEL", "").strip(),
            deepseek_api_key=SecretStr(os.getenv("DEEPSEEK_API_KEY", "")),
            deepseek_model=os.getenv("DEEPSEEK_MODEL") or model_name,
            deepseek_base_url=os.getenv(
                "DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"
            ),
            deepseek_request_timeout=float(
                os.getenv("DEEPSEEK_REQUEST_TIMEOUT", deepseek_timeout_default)
            ),
            deepseek_thinking=os.getenv("DEEPSEEK_THINKING", "").strip().lower(),
            deepseek_reasoning_effort=os.getenv("DEEPSEEK_REASONING_EFFORT", "")
            .strip()
            .lower(),
            groq_api_key=SecretStr(os.getenv("GROQ_API_KEY", "")),
            groq_model=os.getenv("GROQ_MODEL") or model_name,
            groq_base_url=os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
            groq_request_timeout=float(os.getenv("GROQ_REQUEST_TIMEOUT", "60")),
            groq_rpm=int(os.getenv("GROQ_RPM", "30")),
            groq_tpm=int(os.getenv("GROQ_TPM", "12000")),
            gemini_api_key=SecretStr(os.getenv("GEMINI_API_KEY", "")),
            gemini_model=os.getenv("GEMINI_MODEL") or model_name,
            gemini_request_timeout=float(os.getenv("GEMINI_REQUEST_TIMEOUT", "120")),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
            ollama_model=os.getenv("OLLAMA_MODEL") or model_name,
            ollama_num_ctx=int(os.getenv("OLLAMA_NUM_CTX", "32768")),
            llm_context_tokens=int(os.getenv("LLM_CONTEXT_TOKENS", "100000")),
            llm_max_output_tokens=int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "8192")),
            job_deadline_s=int(os.getenv("JOB_DEADLINE_S", "3600")),
            job_max_tokens=int(os.getenv("JOB_MAX_TOKENS", "0")),
            job_max_cost_usd=float(os.getenv("JOB_MAX_COST_USD", "0")),
            otel_tracing=env_bool("OTEL_TRACING", default=False),
            otel_traces_file=os.getenv("OTEL_TRACES_FILE", "").strip()
            or ".filings_agent/traces.jsonl",
            index_llm_provider=os.getenv("INDEX_LLM_PROVIDER", "").strip().lower(),
            index_llm_model=os.getenv("INDEX_LLM_MODEL", "").strip(),
            period_llm_provider=os.getenv("PERIOD_LLM_PROVIDER", "").strip().lower(),
            period_llm_model=os.getenv("PERIOD_LLM_MODEL", "").strip(),
            llm_chat_max_retries=min(
                MAX_RETRY_LIMIT, max(0, int(os.getenv("LLM_CHAT_MAX_RETRIES", "1")))
            ),
            agent_max_retries=min(
                MAX_RETRY_LIMIT, max(1, int(os.getenv("AGENT_MAX_RETRIES", "3")))
            ),
            filings_llm_request_timeout=max(
                1.0, float(os.getenv("FILINGS_LLM_REQUEST_TIMEOUT", "120"))
            ),
            llm_wait_log_seconds=max(
                1.0, float(os.getenv("LLM_WAIT_LOG_SECONDS", "30"))
            ),
            agent_max_steps=agent_max_steps,
            llm_cache_enabled=env_bool("LLM_CACHE", default=False),
            llm_cache_dir=os.getenv("LLM_CACHE_DIR", ".llm_cache"),
            strict_accuracy=env_bool("STRICT_ACCURACY", default=is_earnings),
            save_unverified_values=env_bool("SAVE_UNVERIFIED_VALUES", default=True),
            agent_decision_enabled=env_bool("AGENT_DECISION_ENABLED", default=False),
            guidance_enabled=env_bool("GUIDANCE_ENABLED", default=True),
            guidance_llm_enabled=env_bool("GUIDANCE_LLM_ENABLED", default=True),
            guidance_max_records=int(os.getenv("GUIDANCE_MAX_RECORDS", "15")),
            guidance_max_chars=int(os.getenv("GUIDANCE_MAX_CHARS", "200000")),
            memory_enabled=env_bool(
                "MEMORY_ENABLED", default=False, strict=is_earnings
            ),
            prompt_history_periods=int(os.getenv("PROMPT_HISTORY_PERIODS", "3")),
            http_timeout=30,
            document_fetch_allowed_hosts=tuple(
                h.strip().lower().lstrip(".")
                for h in os.getenv("DOCUMENT_FETCH_ALLOWED_HOSTS", "").split(",")
                if h.strip()
            ),
            document_fetch_max_bytes=int(
                os.getenv("DOCUMENT_FETCH_MAX_BYTES", "50000000")
            ),
            extraction_max_chars=int(os.getenv("EXTRACTION_MAX_CHARS", "3000000")),
            target_statements_raw=target_raw,
            target_statements=target_list,
            deaccumulate_ytd_cashflow=env_bool(
                "DEACCUMULATE_YTD_CASHFLOW", default=True, empty_is_false=False
            ),
            fetch_exhibit_max_chars=int(
                os.getenv("FETCH_EXHIBIT_MAX_CHARS", "3000000")
            ),
            fetch_total_max_chars=int(os.getenv("FETCH_TOTAL_MAX_CHARS", "4000000")),
            run_logs_enabled=env_bool(
                "RUN_LOGS_ENABLED", default=True, empty_is_false=False
            ),
            run_logs_dir=os.getenv("RUN_LOGS_DIR", "logs"),
            calculate_q4_after_annual=env_bool(
                "CALCULATE_Q4_AFTER_ANNUAL", default=True
            ),
            q4_allow_incomplete=env_bool("Q4_ALLOW_INCOMPLETE", default=False),
            sec_user_agent=os.getenv("SEC_USER_AGENT", ""),
            sec_html_download_path=os.getenv("SEC_HTML_DOWNLOAD_PATH") or None,
            sec_no_download_html=env_bool("SEC_NO_DOWNLOAD_HTML", default=False),
            sixk_report_body_min_kb=int(os.getenv("SIXK_REPORT_BODY_MIN_KB", "512")),
            edgar_rate_limit=sec_rate_limit(),
            agent_audit_enabled=env_bool("AGENT_AUDIT_ENABLED", default=True),
            agent_audit_log=os.getenv("AGENT_AUDIT_LOG") or None,
            agent_state_dir=os.getenv("AGENT_STATE_DIR") or ".filings_agent",
            agent_session_file=os.getenv("AGENT_SESSION_FILE") or None,
        )
        # SEC-5 (D-100): mask the keys in logs, progress and job errors.
        for secret in (
            settings.deepseek_api_key,
            settings.groq_api_key,
            settings.gemini_api_key,
        ):
            register_secret(secret.get_secret_value())
        return settings
