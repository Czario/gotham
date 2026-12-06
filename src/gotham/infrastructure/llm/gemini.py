"""Google Gemini ADK BaseLlm adapter and one-shot text adapter (Stage 4 C5)."""

from __future__ import annotations

import logging
import time
from typing import Any

from google.adk.models.google_llm import Gemini

from gotham.harness.models.registry import ModelSpec

logger = logging.getLogger(__name__)


def build_gemini_adk_llm(
    spec: ModelSpec,
    *,
    api_key: str,
) -> Gemini:
    """Build a Google ADK :class:`Gemini` (``BaseLlm``) configured from *spec*."""
    from google import genai
    from google.genai import types

    if not api_key:
        raise ValueError("LLM_PROVIDER=gemini but GEMINI_API_KEY is not set")
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=int(spec.timeout_s * 1000)),
    )
    return Gemini(model=spec.model_id, client=client)


class GeminiInvokeAdapter:
    """One-shot ``invoke(str) -> str`` adapter built on ``google-genai``."""

    def __init__(self, client: Any, model: str, config: Any) -> None:
        self._client = client
        self._model = model
        self._config = config

    def invoke(self, prompt: str) -> str:
        _t0 = time.perf_counter()
        response = self._client.models.generate_content(
            model=self._model,
            contents=prompt,
            config=self._config,
        )
        _elapsed = time.perf_counter() - _t0
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            logger.debug(  # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
                "gemini tokens — prompt: %s  candidates: %s  total: %s  (%.1fs)",
                getattr(usage, "prompt_token_count", "?"),
                getattr(usage, "candidates_token_count", "?"),
                getattr(usage, "total_token_count", "?"),
                _elapsed,
            )
        else:
            logger.debug("gemini invoke took %.1fs", _elapsed)
        text = getattr(response, "text", None)
        return text if isinstance(text, str) else str(text)


def build_gemini_text_llm(
    spec: ModelSpec,
    *,
    api_key: str,
    format_json: bool = False,
    json_schema: dict[str, Any] | None = None,
) -> GeminiInvokeAdapter:
    """Build a one-shot Gemini text adapter matching pre-C5 request parameters."""
    from google import genai
    from google.genai import types

    if not api_key:
        raise ValueError("LLM_PROVIDER=gemini but GEMINI_API_KEY is not set")
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=int(spec.timeout_s * 1000)),
    )
    config_kwargs: dict[str, Any] = {"temperature": spec.temperature}
    if spec.max_output_tokens:
        config_kwargs["max_output_tokens"] = spec.max_output_tokens  # HAR-15a
    if json_schema is not None or format_json:
        config_kwargs["response_mime_type"] = "application/json"
    gen_config = types.GenerateContentConfig(**config_kwargs)
    return GeminiInvokeAdapter(client, spec.model_id, gen_config)


__all__ = [
    "GeminiInvokeAdapter",
    "build_gemini_adk_llm",
    "build_gemini_text_llm",
]
