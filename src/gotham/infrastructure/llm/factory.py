"""Unified LLM provider factory (Stage 4 C5).

Replaces the duplicate ``filings_llm.py`` and ``earnings_llm.py`` modules with
one provider layer backed by :class:`gotham.harness.models.registry.ModelRegistry`
and Google ADK ``BaseLlm`` adapters (``Gemini`` and ``GothamLiteLlm``).

Exports:
- :func:`resolve_model_spec` — resolve a typed :class:`ModelSpec` for a profile/role
- :func:`build_adk_llm` — build a Google ADK ``BaseLlm`` (for ADK ``LlmAgent``)
- :func:`build_llm` / :func:`build_filings_llm` / :func:`build_earnings_llm` —
  one-shot ``invoke(str) -> str`` clients
- :func:`build_chat_llm` / :func:`build_filings_chat_llm` /
  :func:`build_earnings_chat_llm` — tool-calling chat clients (used by the
  agent loops until C7 switches them to ADK ``LlmAgent``)
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from google.adk.models.base_llm import BaseLlm

from gotham.harness.models.registry import (
    DEFAULT_MODEL_REGISTRY,
    ModelRegistry,
    ModelSpec,
    normalize_provider,
)
from gotham.infrastructure.config import earnings as earnings_cfg
from gotham.infrastructure.config import filings as filings_cfg
from gotham.infrastructure.config.settings import Settings
from gotham.domain.errors import ConfigError
from gotham.infrastructure.llm.cache import CachedLLM
from gotham.infrastructure.llm.clients import OllamaChat, OllamaText, OpenAIChat
from gotham.infrastructure.llm.gemini import (
    build_gemini_adk_llm,
    build_gemini_text_llm,
)
from gotham.infrastructure.llm.litellm_models import (
    GroqInvokeAdapter,
    OpenAIInvokeAdapter,
    build_litellm_adk_llm,
)
from gotham.infrastructure.llm.rate_limit import GroqRateLimiter

logger = logging.getLogger(__name__)

ProfileName = Literal["filings", "earnings"]

_filings_groq_limiter = GroqRateLimiter(
    rpm=filings_cfg.GROQ_RPM,
    tpm=filings_cfg.GROQ_TPM,
)
_earnings_groq_limiter = GroqRateLimiter(
    rpm=earnings_cfg.GROQ_RPM,
    tpm=earnings_cfg.GROQ_TPM,
)


#: Smallest Ollama window that holds the fixed prompts (about 7k tokens for
#: earnings) plus a document and the reply (HAR-2, D-84).
OLLAMA_MIN_NUM_CTX = 16384


def _profile_cfg(profile: ProfileName) -> Any:
    return filings_cfg if profile == "filings" else earnings_cfg


def _configured_filings_chat_retries() -> int:
    try:
        val = int(getattr(filings_cfg, "LLM_CHAT_MAX_RETRIES", 1))
        cap = int(getattr(filings_cfg, "MAX_RETRY_LIMIT", 3))
        return min(cap, max(0, val))
    except (TypeError, ValueError):
        return 1


def _resolve_api_key(
    provider: str,
    *,
    profile: ProfileName,
    settings: Settings | None = None,
) -> str:
    cfg = _profile_cfg(profile)
    if provider == "deepseek":
        if settings is not None and settings.deepseek_api_key.get_secret_value():
            return settings.deepseek_api_key.get_secret_value()
        return str(getattr(cfg, "DEEPSEEK_API_KEY", "") or "")
    if provider == "groq":
        if settings is not None and settings.groq_api_key.get_secret_value():
            return settings.groq_api_key.get_secret_value()
        return str(getattr(cfg, "GROQ_API_KEY", "") or "")
    if provider == "gemini":
        if settings is not None and settings.gemini_api_key.get_secret_value():
            return settings.gemini_api_key.get_secret_value()
        return str(getattr(cfg, "GEMINI_API_KEY", "") or "")
    return ""


def _resolve_model_id(
    provider: str,
    *,
    profile: ProfileName,
    role: str | None = None,
    model: str | None = None,
) -> str:
    if model:
        return model
    if profile == "filings":
        return str(filings_cfg.get_model_name(provider, role=role))
    # Earnings profile uses its per-provider model IDs, which come from .env
    # (``<PROVIDER>_MODEL`` or ``MODEL_NAME``); there is no built-in default.
    per_provider = {
        "groq": earnings_cfg.GROQ_MODEL,
        "deepseek": earnings_cfg.DEEPSEEK_MODEL,
        "gemini": earnings_cfg.GEMINI_MODEL,
    }
    model_id = str(per_provider.get(provider, earnings_cfg.OLLAMA_MODEL) or "")
    if not model_id:
        raise ValueError(
            f"MODEL_NAME (or {provider.upper()}_MODEL) must be set in .env "
            f"when LLM_PROVIDER={provider!r}"
        )
    return model_id


def _resolve_timeout(
    provider: str,
    *,
    profile: ProfileName,
    request_timeout: float | None,
) -> float:
    if request_timeout is not None:
        return float(request_timeout)
    cfg = _profile_cfg(profile)
    if provider == "groq":
        timeout = float(cfg.GROQ_REQUEST_TIMEOUT)
    elif provider == "deepseek":
        timeout = float(cfg.DEEPSEEK_REQUEST_TIMEOUT)
    elif provider == "gemini":
        timeout = float(cfg.GEMINI_REQUEST_TIMEOUT)
    else:
        timeout = 120.0
    if profile == "filings":
        # A stalled request must not hold a filing for the provider's whole
        # timeout (DeepSeek 240s, times each retry): D-165.
        cap = float(getattr(filings_cfg, "FILINGS_LLM_REQUEST_TIMEOUT", 0) or 0)
        if cap > 0:
            timeout = min(timeout, cap)
    return timeout


def _resolve_base_url(provider: str, *, profile: ProfileName) -> str | None:
    cfg = _profile_cfg(profile)
    if provider == "groq":
        return str(cfg.GROQ_BASE_URL)
    if provider == "deepseek":
        return str(cfg.DEEPSEEK_BASE_URL)
    if provider == "ollama":
        if not cfg.OLLAMA_BASE_URL:
            raise ConfigError(
                "OLLAMA_BASE_URL must be set in .env to use Ollama "
                "(OLLAMA_BASE_URL_DOCKER for the worker container)"
            )
        return str(cfg.OLLAMA_BASE_URL)
    return None


def _max_tokens_kwargs(spec: ModelSpec) -> dict[str, Any]:
    """OpenAI-compatible reply cap (HAR-15a)."""
    return {"max_tokens": spec.max_output_tokens} if spec.max_output_tokens else {}


def resolve_model_spec(
    *,
    profile: ProfileName = "filings",
    provider: str | None = None,
    model: str | None = None,
    role: str | None = None,
    request_timeout: float | None = None,
    max_retries: int | None = None,
    registry: ModelRegistry | None = None,
) -> ModelSpec:
    """Resolve a typed :class:`ModelSpec` from config/profile/role overrides."""
    reg = registry if registry is not None else DEFAULT_MODEL_REGISTRY
    cfg = _profile_cfg(profile)
    raw_provider = (provider or cfg.LLM_PROVIDER or "").strip().lower()
    if not raw_provider:
        raise ValueError("LLM_PROVIDER must be set in .env")
    norm_provider = normalize_provider(raw_provider)
    model_id = _resolve_model_id(norm_provider, profile=profile, role=role, model=model)
    timeout_s = _resolve_timeout(
        norm_provider, profile=profile, request_timeout=request_timeout
    )
    base_url = _resolve_base_url(norm_provider, profile=profile)

    if max_retries is None:
        retries = _configured_filings_chat_retries() if profile == "filings" else 2
    else:
        cap = int(getattr(filings_cfg, "MAX_RETRY_LIMIT", 3))
        retries = min(cap, max(0, int(max_retries)))

    thinking = (
        str(getattr(filings_cfg, "DEEPSEEK_THINKING", "") or "") or None
        if profile == "filings" and norm_provider == "deepseek"
        else None
    )
    reasoning_effort = (
        str(getattr(filings_cfg, "DEEPSEEK_REASONING_EFFORT", "") or "") or None
        if profile == "filings" and norm_provider == "deepseek"
        else None
    )

    if norm_provider == "ollama" and int(cfg.OLLAMA_NUM_CTX) < OLLAMA_MIN_NUM_CTX:
        raise ConfigError(
            f"OLLAMA_NUM_CTX={int(cfg.OLLAMA_NUM_CTX)} is below the minimum "
            f"{OLLAMA_MIN_NUM_CTX}: Ollama would silently truncate the prompts"
        )
    return reg.resolve(
        provider=norm_provider,
        model_id=model_id,
        temperature=0.0,
        timeout_s=timeout_s,
        max_retries=retries,
        base_url=base_url,
        num_ctx=int(cfg.OLLAMA_NUM_CTX) if norm_provider == "ollama" else None,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
        role=role,
        max_output_tokens=int(getattr(cfg, "LLM_MAX_OUTPUT_TOKENS", 0) or 0),
    )


def build_adk_llm(
    *,
    profile: ProfileName = "filings",
    provider: str | None = None,
    model: str | None = None,
    role: str | None = None,
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
    request_timeout: float | None = None,
    max_retries: int | None = None,
    settings: Settings | None = None,
    api_key: str | None = None,
    registry: ModelRegistry | None = None,
) -> BaseLlm:
    """Build a Google ADK ``BaseLlm`` (``Gemini`` or ``GothamLiteLlm``)."""
    spec = resolve_model_spec(
        profile=profile,
        provider=provider,
        model=model,
        role=role,
        request_timeout=request_timeout,
        max_retries=max_retries,
        registry=registry,
    )
    resolved_key = (
        api_key
        if api_key is not None
        else _resolve_api_key(spec.provider, profile=profile, settings=settings)
    )
    if spec.provider == "gemini":
        return build_gemini_adk_llm(spec, api_key=resolved_key)
    if spec.provider in ("deepseek", "groq") and not resolved_key:
        env_var = "DEEPSEEK_API_KEY" if spec.provider == "deepseek" else "GROQ_API_KEY"
        raise ValueError(f"LLM_PROVIDER={spec.provider} but {env_var} is not set")
    return build_litellm_adk_llm(
        spec,
        api_key=resolved_key or None,
        format_json=format_json,
        json_schema=json_schema,
    )


def _deepseek_thinking_kwargs(spec: ModelSpec) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if spec.thinking in ("enabled", "disabled"):
        out["extra_body"] = {"thinking": {"type": spec.thinking}}
    if spec.thinking != "disabled" and spec.reasoning_effort:
        out["reasoning_effort"] = spec.reasoning_effort
    return out


def _wrap_cache(
    llm: Any,
    *,
    tag: str,
    profile: ProfileName,
) -> Any:
    cfg = _profile_cfg(profile)
    if not getattr(cfg, "LLM_CACHE_ENABLED", False):
        return llm
    cache_dir = str(getattr(cfg, "LLM_CACHE_DIR", ".llm_cache"))
    # One tool-capable wrapper for both profiles (KB-10 fixed, EA-4, D-75).
    return CachedLLM(llm, tag, cache_dir)


#: Providers with a one-shot text client.
ONE_SHOT_PROVIDERS = ("deepseek", "groq", "ollama", "gemini")


def _refuse_unknown_provider(provider: str, allowed: tuple[str, ...]) -> None:
    if not provider:
        raise ValueError("LLM_PROVIDER must be set in .env")
    if provider not in allowed:
        raise ValueError(
            f"Unsupported LLM_PROVIDER {provider!r}; use one of: {', '.join(allowed)}"
        )


def build_llm(
    *,
    profile: ProfileName = "filings",
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
    request_timeout: float | None = None,
    max_retries: int = 2,
    provider: str | None = None,
    model: str | None = None,
    settings: Settings | None = None,
) -> Any:
    """Build a one-shot ``invoke(str) -> str`` LLM client."""
    _refuse_unknown_provider(
        (provider or _profile_cfg(profile).LLM_PROVIDER or "").strip().lower(),
        ONE_SHOT_PROVIDERS,
    )
    retries = (
        min(3, max(0, int(max_retries))) if profile == "filings" else int(max_retries)
    )
    spec = resolve_model_spec(
        profile=profile,
        provider=provider,
        model=model,
        request_timeout=request_timeout,
        max_retries=retries,
    )
    api_key = _resolve_api_key(spec.provider, profile=profile, settings=settings)

    json_mode = (
        {"response_format": {"type": "json_object"}}
        if json_schema is not None or format_json
        else {}
    )
    json_mode = {**_max_tokens_kwargs(spec), **json_mode}
    if spec.provider == "groq":
        if not api_key:
            raise ValueError("LLM_PROVIDER=groq but GROQ_API_KEY is not set")
        limiter = (
            _filings_groq_limiter if profile == "filings" else _earnings_groq_limiter
        )
        groq_chat = OpenAIChat(
            model=spec.model_id,
            temperature=spec.temperature,
            api_key=api_key,
            base_url=spec.base_url,
            timeout=spec.timeout_s,
            max_retries=retries,
            params=json_mode,
        )
        llm: Any = GroqInvokeAdapter(groq_chat, limiter)
        return _wrap_cache(llm, tag=f"groq:{spec.model_id}", profile=profile)

    if spec.provider == "deepseek":
        if not api_key:
            raise ValueError("LLM_PROVIDER=deepseek but DEEPSEEK_API_KEY is not set")
        deepseek_chat = OpenAIChat(
            model=spec.model_id,
            temperature=spec.temperature,
            api_key=api_key,
            base_url=spec.base_url,
            timeout=spec.timeout_s,
            max_retries=retries,
            params={**_deepseek_thinking_kwargs(spec), **json_mode},
        )
        llm = OpenAIInvokeAdapter(deepseek_chat)
        return _wrap_cache(llm, tag=f"deepseek:{spec.model_id}", profile=profile)

    if spec.provider == "gemini":
        llm = build_gemini_text_llm(
            spec,
            api_key=api_key,
            format_json=format_json,
            json_schema=json_schema,
        )
        return _wrap_cache(llm, tag=f"gemini:{spec.model_id}", profile=profile)

    llm = OllamaText(
        base_url=spec.base_url,
        model=spec.model_id,
        temperature=spec.temperature,
        num_ctx=spec.num_ctx,
        num_predict=spec.max_output_tokens,
        format=json_schema
        if json_schema is not None
        else "json"
        if format_json
        else "",
        timeout=request_timeout,
    )
    return _wrap_cache(llm, tag=f"ollama:{spec.model_id}", profile=profile)


#: Providers with a tool-calling chat client (HAR-16). Any other name is refused:
#: an unknown provider never becomes another one (D-227).
AGENT_LOOP_PROVIDERS = ("deepseek", "groq", "ollama")
_GEMINI_AGENT_ERROR = (
    "LLM_PROVIDER=gemini cannot run the agent loops (gotham has no Gemini "
    "tool-calling client); use deepseek, groq or ollama"
)


def require_agent_provider(profile: ProfileName = "filings") -> str:
    """Raise ``ConfigError`` at startup when ``.env`` does not fully say which
    models to use, or names a provider that cannot run the agent loops
    (HAR-16, D-93, D-227); returns the provider name."""
    provider = str(_profile_cfg(profile).LLM_PROVIDER or "").strip().lower()
    if provider == "gemini":
        raise ConfigError(_GEMINI_AGENT_ERROR)
    _check_route("LLM_PROVIDER", provider, None, profile, AGENT_LOOP_PROVIDERS)
    if profile == "earnings":
        cfg = earnings_cfg
        for step, step_provider, step_model, allowed in (
            (
                "PERIOD",
                cfg.PERIOD_LLM_PROVIDER,
                cfg.PERIOD_LLM_MODEL,
                AGENT_LOOP_PROVIDERS,
            ),
            (
                "INDEX",
                cfg.INDEX_LLM_PROVIDER,
                cfg.INDEX_LLM_MODEL,
                ONE_SHOT_PROVIDERS,
            ),
        ):
            if not step_provider and not step_model:
                continue  # this step uses LLM_PROVIDER / MODEL_NAME
            if not (step_provider and step_model):
                raise ConfigError(
                    f"set both {step}_LLM_PROVIDER and {step}_LLM_MODEL in .env, "
                    "or leave both empty to use LLM_PROVIDER"
                )
            _check_route(
                f"{step}_LLM_PROVIDER", step_provider, step_model, profile, allowed
            )
    return provider


def _check_route(
    setting: str,
    provider: str,
    model: str | None,
    profile: ProfileName,
    allowed: tuple[str, ...],
) -> None:
    """``ConfigError`` unless *setting* names an allowed, configured provider."""
    if not provider:
        raise ConfigError(f"{setting} must be set in .env")
    if provider not in allowed:
        raise ConfigError(
            f"{setting}={provider} is not supported here; use one of: "
            + ", ".join(allowed)
        )
    try:
        resolve_model_spec(profile=profile, provider=provider, model=model)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def build_chat_llm(
    *,
    profile: ProfileName = "filings",
    request_timeout: float | None = None,
    provider: str | None = None,
    model: str | None = None,
    max_retries: int | None = None,
    role: str | None = None,
    settings: Settings | None = None,
) -> Any:
    """Build a tool-calling chat model (``.bind_tools()``)."""
    cfg = _profile_cfg(profile)
    raw_provider = (provider or cfg.LLM_PROVIDER).strip().lower()
    if raw_provider == "gemini":
        raise ConfigError(_GEMINI_AGENT_ERROR)
    _refuse_unknown_provider(raw_provider, AGENT_LOOP_PROVIDERS)

    spec = resolve_model_spec(
        profile=profile,
        provider=raw_provider,
        model=model,
        role=role,
        request_timeout=request_timeout,
        max_retries=max_retries,
    )
    api_key = _resolve_api_key(spec.provider, profile=profile, settings=settings)

    if spec.provider in ("groq", "deepseek"):
        if spec.provider == "groq" and not api_key:
            raise ValueError("LLM_PROVIDER=groq but GROQ_API_KEY is not set")
        if spec.provider == "deepseek" and not api_key:
            raise ValueError("LLM_PROVIDER=deepseek but DEEPSEEK_API_KEY is not set")

        chat: Any = OpenAIChat(
            model=spec.model_id,
            temperature=spec.temperature,
            api_key=api_key,
            base_url=spec.base_url,
            timeout=spec.timeout_s,
            max_retries=(
                spec.max_retries
                if profile == "filings" or max_retries is not None
                else None
            ),
            params={
                **(
                    _deepseek_thinking_kwargs(spec)
                    if spec.provider == "deepseek"
                    else {}
                ),
                **_max_tokens_kwargs(spec),
            }
            or None,
        )
        return _wrap_cache(
            chat, tag=f"{spec.provider}:{spec.model_id}", profile=profile
        )

    chat = OllamaChat(
        base_url=spec.base_url,
        model=spec.model_id,
        temperature=spec.temperature,
        num_ctx=spec.num_ctx,
        num_predict=spec.max_output_tokens,
    )
    return _wrap_cache(chat, tag=f"ollama:{spec.model_id}", profile=profile)


def build_filings_llm(
    *,
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
    request_timeout: float | None = None,
    max_retries: int = 2,
    provider: str | None = None,
) -> Any:
    """Build a filings-profile one-shot LLM client."""
    return build_llm(
        profile="filings",
        format_json=format_json,
        json_schema=json_schema,
        request_timeout=request_timeout,
        max_retries=max_retries,
        provider=provider,
    )


def build_filings_chat_llm(
    *,
    request_timeout: float | None = None,
    provider: str | None = None,
    max_retries: int | None = None,
    role: str | None = None,
) -> Any:
    """Build a filings-profile tool-calling chat client."""
    return build_chat_llm(
        profile="filings",
        request_timeout=request_timeout,
        provider=provider,
        max_retries=max_retries,
        role=role,
    )


def build_earnings_llm(
    *,
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
    request_timeout: float | None = None,
    max_retries: int = 2,
    provider: str | None = None,
    model: str | None = None,
) -> Any:
    """Build an earnings-profile one-shot LLM client."""
    return build_llm(
        profile="earnings",
        format_json=format_json,
        json_schema=json_schema,
        request_timeout=request_timeout,
        max_retries=max_retries,
        provider=provider,
        model=model,
    )


def build_earnings_chat_llm(
    *,
    request_timeout: float | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> Any:
    """Build an earnings-profile tool-calling chat client."""
    return build_chat_llm(
        profile="earnings",
        request_timeout=request_timeout,
        provider=provider,
        model=model,
    )


__all__ = [
    "ProfileName",
    "build_adk_llm",
    "AGENT_LOOP_PROVIDERS",
    "build_chat_llm",
    "require_agent_provider",
    "build_earnings_chat_llm",
    "build_earnings_llm",
    "build_filings_chat_llm",
    "build_filings_llm",
    "build_llm",
    "resolve_model_spec",
]
