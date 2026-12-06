"""Composition root for Gotham entry points (CLIs, workers, scripts).

Stage 3 (S3.15) establishes the composition root module; Stage 4 (C1–C8) wires
``Settings``, logging bootstrap, storage repositories, gateways, and ADK
runners here and injects them into application use cases.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gotham.infrastructure.config.settings import env_str, sec_user_agent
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


def company_profile_kwargs(html_dir: Any = None) -> dict[str, Any]:
    """Settings for ``refresh_company_profile`` (C12b, D-68).

    ``user_agent``: ``SEC_USER_AGENT`` (``None`` when unset, so the profile
    code keeps its own default); ``html_dir``: the given directory, else
    ``SEC_HTML_DOWNLOAD_PATH``. Read on each call.
    """
    return {
        "user_agent": sec_user_agent(),
        "html_dir": html_dir or env_str("SEC_HTML_DOWNLOAD_PATH") or None,
    }


_USAGE_SINK_REMOVE: Any = None


def install_usage_store(db: Any = None) -> Any:
    """Store one usage record per model call in Mongo ``llm_usage`` (OBS-1, D-80).

    Called once by each worker at startup; a second call replaces the first
    sink. *db* defaults to the configured database. Returns the sink.
    """
    global _USAGE_SINK_REMOVE
    from gotham.harness.tracing.usage import add_usage_sink
    from gotham.infrastructure.config.settings import llm_prices
    from gotham.infrastructure.observability.usage_store import MongoUsageSink

    if db is None:
        from gotham.infrastructure.storage.mongo.client import get_database

        db = get_database()
    sink = MongoUsageSink(db, prices=llm_prices())
    if _USAGE_SINK_REMOVE is not None:
        _USAGE_SINK_REMOVE()
    _USAGE_SINK_REMOVE = add_usage_sink(sink)
    return sink
