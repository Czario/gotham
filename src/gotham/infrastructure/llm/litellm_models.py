"""LiteLLM-backed ADK BaseLlm adapter and text-invoke adapters (Stage 4 C5).

Covers DeepSeek, Groq, Ollama, OpenAI, and Anthropic (Claude) through Google
ADK's :class:`google.adk.models.lite_llm.LiteLlm` (``BaseLlm``).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from google.adk.models.lite_llm import LiteLlm

from gotham.harness.models.registry import ModelSpec
from gotham.infrastructure.llm.rate_limit import GroqRateLimiter

logger = logging.getLogger(__name__)


def build_litellm_request_kwargs(
    spec: ModelSpec,
    *,
    api_key: str | None = None,
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate a :class:`ModelSpec` into LiteLLM completion kwargs."""
    kwargs: dict[str, Any] = {
        "temperature": spec.temperature,
        "timeout": spec.timeout_s,
        "num_retries": spec.max_retries,
    }
    if api_key:
        kwargs["api_key"] = api_key
    if spec.base_url:
        kwargs["api_base"] = spec.base_url
    if spec.provider == "deepseek":
        if spec.thinking in ("enabled", "disabled"):
            kwargs["extra_body"] = {"thinking": {"type": spec.thinking}}
        if spec.thinking != "disabled" and spec.reasoning_effort:
            kwargs["reasoning_effort"] = spec.reasoning_effort
    if spec.provider == "ollama" and spec.num_ctx is not None:
        kwargs["num_ctx"] = spec.num_ctx
    if spec.max_output_tokens:
        kwargs["max_tokens"] = spec.max_output_tokens  # HAR-15a
    if json_schema is not None:
        if spec.provider == "ollama":
            kwargs["format"] = json_schema
        else:
            kwargs["response_format"] = {"type": "json_object"}
    elif format_json:
        if spec.provider == "ollama":
            kwargs["format"] = "json"
        else:
            kwargs["response_format"] = {"type": "json_object"}
    return kwargs


class GothamLiteLlm(LiteLlm):
    """ADK ``BaseLlm`` wrapping LiteLLM with Gotham's :class:`ModelSpec`."""

    spec: ModelSpec

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str | None = None,
        format_json: bool = False,
        json_schema: dict[str, Any] | None = None,
    ) -> None:
        extra = build_litellm_request_kwargs(
            spec,
            api_key=api_key,
            format_json=format_json,
            json_schema=json_schema,
        )
        super().__init__(model=spec.litellm_model_id, spec=spec, **extra)
        # Ensure `spec` is not forwarded to litellm.acompletion as a kwarg.
        self._additional_args.pop("spec", None)

    @property
    def request_kwargs(self) -> dict[str, Any]:
        """Return a copy of the completion kwargs sent to LiteLLM."""
        return dict(self._additional_args)


def build_litellm_adk_llm(
    spec: ModelSpec,
    *,
    api_key: str | None = None,
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
) -> GothamLiteLlm:
    """Build a :class:`GothamLiteLlm` (ADK ``BaseLlm``) for *spec*."""
    return GothamLiteLlm(
        spec,
        api_key=api_key,
        format_json=format_json,
        json_schema=json_schema,
    )


class GroqInvokeAdapter:
    """One-shot Groq adapter with rate limiting and token-usage logging."""

    def __init__(self, chat_model: Any, rate_limiter: GroqRateLimiter) -> None:
        self._chat = chat_model
        self._limiter = rate_limiter

    def invoke(self, prompt: str) -> str:
        estimated_tokens = len(prompt) // 4 + 800
        token_entry = self._limiter.acquire(estimated_tokens)
        _t0 = time.perf_counter()
        try:
            msg = self._chat.invoke(prompt)
        except Exception:
            self._limiter.update_actual(token_entry, 0)
            raise
        _elapsed = time.perf_counter() - _t0
        usage = getattr(msg, "response_metadata", {}).get("token_usage") or {}
        if usage:
            logger.debug(  # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
                "groq tokens — prompt: %s  completion: %s  total: %s  (%.1fs)",
                usage.get("prompt_tokens", "?"),
                usage.get("completion_tokens", "?"),
                usage.get("total_tokens", "?"),
                _elapsed,
            )
            actual_tokens = usage.get("total_tokens", estimated_tokens)
            self._limiter.update_actual(token_entry, actual_tokens)
        else:
            logger.debug("groq invoke took %.1fs", _elapsed)
        content = getattr(msg, "content", msg)
        return content if isinstance(content, str) else str(content)


class OpenAIInvokeAdapter:
    """One-shot pass-through adapter for OpenAI-compatible APIs (DeepSeek, etc.)."""

    def __init__(self, chat_model: Any) -> None:
        self._chat = chat_model

    def invoke(self, prompt: str) -> str:
        _t0 = time.perf_counter()
        msg = self._chat.invoke(prompt)
        _elapsed = time.perf_counter() - _t0
        content = getattr(msg, "content", msg)
        if usage := getattr(msg, "response_metadata", {}).get("token_usage"):
            logger.debug(  # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
                "openai tokens — prompt: %s  completion: %s  total: %s  (%.1fs)",
                usage.get("prompt_tokens", "?"),
                usage.get("completion_tokens", "?"),
                usage.get("total_tokens", "?"),
                _elapsed,
            )
        else:
            logger.debug("openai invoke took %.1fs", _elapsed)
        return content if isinstance(content, str) else str(content)


__all__ = [
    "GothamLiteLlm",
    "GroqInvokeAdapter",
    "OpenAIInvokeAdapter",
    "build_litellm_adk_llm",
    "build_litellm_request_kwargs",
]
