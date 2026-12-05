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

import functools
import logging
from typing import Any, Literal

from google.adk.models.base_llm import BaseLlm

from gotham.harness.models.registry import (
    DEFAULT_MODEL_REGISTRY,
    ModelRegistry,
    ModelSpec,
    normalize_provider,
)
from gotham.harness.models import messages as gm
from gotham.harness.tools.schema import to_openai_tools
from gotham.infrastructure.config import earnings as earnings_cfg
from gotham.infrastructure.config import filings as filings_cfg
from gotham.infrastructure.config.settings import Settings
from gotham.infrastructure.llm.cache import BasicCachedLLM, CachedLLM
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
    admit_oversize=True,
)
_earnings_groq_limiter = GroqRateLimiter(
    rpm=earnings_cfg.GROQ_RPM,
    tpm=earnings_cfg.GROQ_TPM,
    admit_oversize=False,
)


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
    # Earnings profile falls back to its configured per-provider model IDs.
    if provider == "groq":
        return str(earnings_cfg.GROQ_MODEL)
    if provider == "deepseek":
        return str(earnings_cfg.DEEPSEEK_MODEL)
    if provider == "gemini":
        return str(earnings_cfg.GEMINI_MODEL)
    return str(earnings_cfg.OLLAMA_MODEL)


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
        return float(cfg.GROQ_REQUEST_TIMEOUT)
    if provider == "deepseek":
        return float(cfg.DEEPSEEK_REQUEST_TIMEOUT)
    if provider == "gemini":
        return float(cfg.GEMINI_REQUEST_TIMEOUT)
    return 120.0


def _resolve_base_url(provider: str, *, profile: ProfileName) -> str | None:
    cfg = _profile_cfg(profile)
    if provider == "groq":
        return str(cfg.GROQ_BASE_URL)
    if provider == "deepseek":
        return str(cfg.DEEPSEEK_BASE_URL)
    if provider == "ollama":
        return str(cfg.OLLAMA_BASE_URL)
    return None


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
    raw_provider = (provider or cfg.LLM_PROVIDER).strip().lower()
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
    if profile == "earnings":
        return BasicCachedLLM(llm, tag, cache_dir)
    return CachedLLM(llm, tag, cache_dir)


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

    if spec.provider == "groq":
        from langchain_openai import ChatOpenAI

        if not api_key:
            raise ValueError("LLM_PROVIDER=groq but GROQ_API_KEY is not set")
        kwargs: dict[str, Any] = {
            "model": spec.model_id,
            "temperature": spec.temperature,
            "api_key": api_key,
            "base_url": spec.base_url,
            "timeout": spec.timeout_s,
            "max_retries": retries,
        }
        if json_schema is not None or format_json:
            kwargs["model_kwargs"] = {"response_format": {"type": "json_object"}}
        limiter = (
            _filings_groq_limiter if profile == "filings" else _earnings_groq_limiter
        )
        llm: Any = GroqInvokeAdapter(ChatOpenAI(**kwargs), limiter)
        return _wrap_cache(llm, tag=f"groq:{spec.model_id}", profile=profile)

    if spec.provider == "deepseek":
        from langchain_openai import ChatOpenAI

        if not api_key:
            raise ValueError("LLM_PROVIDER=deepseek but DEEPSEEK_API_KEY is not set")
        kwargs = {
            "model": spec.model_id,
            "temperature": spec.temperature,
            "api_key": api_key,
            "base_url": spec.base_url,
            "timeout": spec.timeout_s,
            "max_retries": retries,
            **_deepseek_thinking_kwargs(spec),
        }
        if json_schema is not None or format_json:
            kwargs["model_kwargs"] = {"response_format": {"type": "json_object"}}
        llm = OpenAIInvokeAdapter(ChatOpenAI(**kwargs))
        return _wrap_cache(llm, tag=f"deepseek:{spec.model_id}", profile=profile)

    if spec.provider == "gemini":
        llm = build_gemini_text_llm(
            spec,
            api_key=api_key,
            format_json=format_json,
            json_schema=json_schema,
        )
        return _wrap_cache(llm, tag=f"gemini:{spec.model_id}", profile=profile)

    from langchain_ollama import OllamaLLM

    kwargs = {
        "base_url": spec.base_url,
        "model": spec.model_id,
        "temperature": spec.temperature,
        "num_ctx": spec.num_ctx,
    }
    if json_schema is not None:
        kwargs["format"] = json_schema
    elif format_json:
        kwargs["format"] = "json"
    if request_timeout is not None:
        kwargs["client_kwargs"] = {"timeout": request_timeout}
    llm = OllamaLLM(**kwargs)
    return _wrap_cache(llm, tag=f"ollama:{spec.model_id}", profile=profile)


def _to_langchain(messages: Any) -> Any:
    from langchain_core import messages as lc

    if not isinstance(messages, list):
        return messages  # a plain prompt string
    # same text, LangChain's class (no prompt is authored here)
    same_class = {gm.SystemMessage: lc.SystemMessage, gm.HumanMessage: lc.HumanMessage}
    out: list[Any] = []
    for m in messages:
        if type(m) in same_class:
            out.append(same_class[type(m)](content=m.content))
        elif isinstance(m, gm.ToolMessage):
            out.append(lc.ToolMessage(content=m.content, tool_call_id=m.tool_call_id))
        else:  # gm.AIMessage
            out.append(
                lc.AIMessage(
                    content=m.content,
                    tool_calls=[
                        {"name": c["name"], "args": c["args"], "id": c["id"]}
                        for c in m.tool_calls
                    ],
                    invalid_tool_calls=[
                        {k: c[k] for k in ("name", "args", "id", "error")}
                        for c in m.invalid_tool_calls
                    ],
                    usage_metadata=m.usage_metadata,  # type: ignore[arg-type]
                    response_metadata=m.response_metadata,
                    id=m.id,
                )
            )
    return out


def _from_langchain(reply: Any) -> gm.AIMessage:
    return gm.AIMessage(
        content=reply.content,
        tool_calls=list(reply.tool_calls),
        invalid_tool_calls=list(reply.invalid_tool_calls),
        usage_metadata=dict(reply.usage_metadata) if reply.usage_metadata else None,
        response_metadata=dict(reply.response_metadata),
        id=reply.id,
    )


@functools.cache
def _speaks_gotham(chat_class: type) -> type:
    """*chat_class* taking gotham ``Tool`` objects and messages (D-58, D-59).

    Tools are sent as ``Tool.openai_schema()``; messages are converted to
    LangChain's on the way in and the reply back. Goes with LangChain (C8f2).
    """

    class _Chat(chat_class):  # type: ignore[valid-type,misc]
        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return super().bind_tools(to_openai_tools(list(tools)), **kwargs)

        def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
            reply = super().invoke(_to_langchain(input), config, **kwargs)
            return _from_langchain(reply)

    _Chat.__name__ = _Chat.__qualname__ = chat_class.__name__
    return _Chat


def build_chat_llm(
    *,
    profile: ProfileName = "filings",
    request_timeout: float | None = None,
    provider: str | None = None,
    max_retries: int | None = None,
    role: str | None = None,
    settings: Settings | None = None,
) -> Any:
    """Build a tool-calling chat model (``.bind_tools()``)."""
    cfg = _profile_cfg(profile)
    raw_provider = (provider or cfg.LLM_PROVIDER).strip().lower()
    if raw_provider == "gemini":
        raise ValueError(
            "Agent pipeline is not available with the Gemini provider. "
            "Switch to groq, deepseek, or ollama."
        )

    spec = resolve_model_spec(
        profile=profile,
        provider=raw_provider,
        role=role,
        request_timeout=request_timeout,
        max_retries=max_retries,
    )
    api_key = _resolve_api_key(spec.provider, profile=profile, settings=settings)

    if spec.provider in ("groq", "deepseek"):
        from langchain_openai import ChatOpenAI

        if spec.provider == "groq" and not api_key:
            raise ValueError("LLM_PROVIDER=groq but GROQ_API_KEY is not set")
        if spec.provider == "deepseek" and not api_key:
            raise ValueError("LLM_PROVIDER=deepseek but DEEPSEEK_API_KEY is not set")

        chat_kwargs: dict[str, Any] = {
            "model": spec.model_id,
            "temperature": spec.temperature,
            "api_key": api_key,
            "base_url": spec.base_url,
            "timeout": spec.timeout_s,
        }
        if profile == "filings" or max_retries is not None:
            chat_kwargs["max_retries"] = spec.max_retries
        if spec.provider == "deepseek":
            chat_kwargs.update(_deepseek_thinking_kwargs(spec))
        chat: Any = _speaks_gotham(ChatOpenAI)(**chat_kwargs)
        return _wrap_cache(
            chat, tag=f"{spec.provider}:{spec.model_id}", profile=profile
        )

    from langchain_ollama import ChatOllama

    # Any other provider name falls through to Ollama (as before C5): the
    # server URL and context size are Ollama's even when the name was not.
    ollama = (
        spec
        if spec.provider == "ollama"
        else resolve_model_spec(
            profile=profile,
            provider="ollama",
            role=role,
            request_timeout=request_timeout,
            max_retries=max_retries,
        )
    )
    chat = _speaks_gotham(ChatOllama)(
        base_url=ollama.base_url,
        model=spec.model_id,
        temperature=spec.temperature,
        num_ctx=ollama.num_ctx,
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
) -> Any:
    """Build an earnings-profile tool-calling chat client."""
    return build_chat_llm(
        profile="earnings",
        request_timeout=request_timeout,
        provider=provider,
    )


__all__ = [
    "ProfileName",
    "build_adk_llm",
    "build_chat_llm",
    "build_earnings_chat_llm",
    "build_earnings_llm",
    "build_filings_chat_llm",
    "build_filings_llm",
    "build_llm",
    "resolve_model_spec",
]
