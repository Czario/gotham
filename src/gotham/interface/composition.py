"""Composition root for Gotham entry points (CLIs, workers, scripts).

Stage 3 (S3.15) establishes the composition root module; Stage 4 (C1–C8) wires
``Settings``, logging bootstrap, storage repositories, gateways, and ADK
runners here and injects them into application use cases.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gotham.infrastructure.observability.logging import configure as configure_logging


@dataclass
class AppContainer:
    """Dependency container assembled at process startup."""

    settings: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


def build_container(**overrides: Any) -> AppContainer:
    """Create a minimal container for entry points (expanded in Stage 4)."""
    settings = overrides.pop("settings", None)
    return AppContainer(settings=settings, extra=dict(overrides))


__all__ = ["AppContainer", "build_container", "configure_logging"]
