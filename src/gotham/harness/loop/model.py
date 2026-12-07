"""The model each agent loop runs on, installed by the composition root (D-140).

The harness sits below infrastructure, so the loops do not read provider
settings or build chat models themselves. The composition root
(``gotham.interface.composition.install_runtime``) installs one
:class:`LoopModel` per profile (``"earnings"``, ``"filings"``); the loops
look it up on each run. ``settings`` is read at call time, so a changed
setting takes effect on the next run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol

from gotham.domain.errors import ConfigError


class LoopSettings(Protocol):
    """Settings a loop reads (a config module satisfies this)."""

    LLM_PROVIDER: str
    LLM_CONTEXT_TOKENS: int
    OLLAMA_NUM_CTX: int
    LLM_MAX_OUTPUT_TOKENS: int
    AGENT_MAX_STEPS: int


@dataclass(frozen=True)
class LoopModel:
    """Settings and chat-model factory of one loop profile."""

    settings: LoopSettings
    #: builds the tool-calling chat model; raises ``ValueError`` when the
    #: provider or model is missing
    build_chat_llm: Callable[..., Any]
    #: raises ``ValueError`` unless a model name is configured (filings only)
    require_model: Callable[[], None] | None = None


_MODELS: dict[str, LoopModel] = {}


def configure_loop_model(profile: str, model: LoopModel) -> None:
    """Install the model of *profile* (called by the composition root)."""
    _MODELS[profile] = model


def loop_model(profile: str) -> LoopModel:
    """The installed model of *profile*; ``ConfigError`` when none is."""
    try:
        return _MODELS[profile]
    except KeyError:
        raise ConfigError(
            f"no {profile!r} loop model installed: entry points call "
            "gotham.interface.composition.install_runtime() first"
        ) from None
