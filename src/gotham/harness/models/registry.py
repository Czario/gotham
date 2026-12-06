"""Model registry: maps provider/role -> typed ModelSpec & capabilities (Stage 4 C5).

This module lives in ``gotham.harness`` and therefore imports **no** provider
SDKs (``litellm``, ``openai``, ``anthropic``, ``google.genai``) and **no**
``gotham.infrastructure`` modules.  ``infrastructure/llm/`` consumes
:class:`ModelSpec` to instantiate ADK ``BaseLlm`` adapters.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

ProviderName = Literal[
    "deepseek",
    "groq",
    "gemini",
    "ollama",
    "openai",
    "anthropic",
]

_KNOWN_PROVIDERS: frozenset[str] = frozenset(
    {"deepseek", "groq", "gemini", "ollama", "openai", "anthropic"}
)

_LITELLM_PREFIX: dict[str, str] = {
    "deepseek": "deepseek",
    "groq": "groq",
    "ollama": "ollama_chat",
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
}


class ModelCapabilities(BaseModel):
    """Static capability metadata for a model family."""

    model_config = ConfigDict(frozen=True)

    context_window: int = 128_000
    max_output_tokens: int | None = None
    supports_tools: bool = True
    supports_json_mode: bool = True
    supports_strict_json_schema: bool = False
    supports_thinking: bool = False


class ModelSpec(BaseModel):
    """Fully resolved, provider-neutral specification for an LLM call."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    model_id: str
    temperature: float = 0.0
    timeout_s: float = 120.0
    max_retries: int = 1
    base_url: str | None = None
    num_ctx: int | None = None
    max_output_tokens: int | None = None  # HAR-15a: reply cap, None = provider default
    thinking: str | None = None
    reasoning_effort: str | None = None
    role: str | None = None
    capabilities: ModelCapabilities = ModelCapabilities()

    @property
    def litellm_model_id(self) -> str:
        """Return the ``<provider>/<model>`` identifier expected by LiteLLM."""
        prefix = _LITELLM_PREFIX[self.provider]
        if self.model_id.startswith(f"{prefix}/"):
            return self.model_id
        return f"{prefix}/{self.model_id}"


_DEFAULT_CAPABILITIES: dict[str, ModelCapabilities] = {
    "deepseek": ModelCapabilities(
        context_window=128_000,
        max_output_tokens=8_192,
        supports_tools=True,
        supports_json_mode=True,
        supports_strict_json_schema=False,
        supports_thinking=True,
    ),
    "groq": ModelCapabilities(
        context_window=128_000,
        max_output_tokens=8_192,
        supports_tools=True,
        supports_json_mode=True,
        supports_strict_json_schema=False,
        supports_thinking=False,
    ),
    "gemini": ModelCapabilities(
        context_window=1_000_000,
        max_output_tokens=65_536,
        supports_tools=True,
        supports_json_mode=True,
        supports_strict_json_schema=True,
        supports_thinking=True,
    ),
    "ollama": ModelCapabilities(
        context_window=32_768,
        max_output_tokens=None,
        supports_tools=True,
        supports_json_mode=True,
        supports_strict_json_schema=True,
        supports_thinking=False,
    ),
    "openai": ModelCapabilities(
        context_window=128_000,
        max_output_tokens=16_384,
        supports_tools=True,
        supports_json_mode=True,
        supports_strict_json_schema=True,
        supports_thinking=True,
    ),
    "anthropic": ModelCapabilities(
        context_window=200_000,
        max_output_tokens=8_192,
        supports_tools=True,
        supports_json_mode=False,
        supports_strict_json_schema=False,
        supports_thinking=True,
    ),
}


def normalize_provider(provider: str) -> ProviderName:
    """Normalize a provider string, falling back to ``ollama`` for unknown values."""
    cleaned = (provider or "ollama").strip().lower()
    if cleaned in _KNOWN_PROVIDERS:
        return cleaned  # type: ignore[return-value]
    return "ollama"


class ModelRegistry:
    """Registry mapping roles and providers to :class:`ModelSpec` instances."""

    def __init__(self) -> None:
        self._role_specs: dict[str, ModelSpec] = {}
        self._capabilities: dict[str, ModelCapabilities] = dict(_DEFAULT_CAPABILITIES)

    def register(self, role: str, spec: ModelSpec) -> None:
        """Bind a named *role* (e.g. ``"hierarchy"``, ``"decide"``) to *spec*."""
        self._role_specs[role.strip().lower()] = spec

    def get(self, role: str) -> ModelSpec | None:
        """Return the registered :class:`ModelSpec` for *role*, or ``None``."""
        return self._role_specs.get(role.strip().lower())

    def capabilities_for(
        self, provider: ProviderName, *, num_ctx: int | None = None
    ) -> ModelCapabilities:
        """Return capability metadata for *provider*, honoring Ollama ``num_ctx``."""
        base = self._capabilities.get(provider, ModelCapabilities())
        if provider == "ollama" and num_ctx is not None and num_ctx > 0:
            return base.model_copy(update={"context_window": num_ctx})
        return base

    def resolve(
        self,
        *,
        provider: str,
        model_id: str,
        temperature: float = 0.0,
        timeout_s: float = 120.0,
        max_retries: int = 1,
        base_url: str | None = None,
        num_ctx: int | None = None,
        thinking: str | None = None,
        reasoning_effort: str | None = None,
        role: str | None = None,
        max_output_tokens: int | None = None,
    ) -> ModelSpec:
        """Build a :class:`ModelSpec` with resolved capabilities."""
        if role:
            registered = self.get(role)
            if registered is not None and not model_id:
                return registered
        norm_provider = normalize_provider(provider)
        caps = self.capabilities_for(norm_provider, num_ctx=num_ctx)
        return ModelSpec(
            provider=norm_provider,
            model_id=model_id,
            temperature=temperature,
            timeout_s=timeout_s,
            max_retries=max_retries,
            base_url=base_url,
            num_ctx=num_ctx if norm_provider == "ollama" else None,
            max_output_tokens=max_output_tokens or None,
            thinking=thinking if norm_provider == "deepseek" else None,
            reasoning_effort=reasoning_effort if norm_provider == "deepseek" else None,
            role=role,
            capabilities=caps,
        )


DEFAULT_MODEL_REGISTRY = ModelRegistry()
