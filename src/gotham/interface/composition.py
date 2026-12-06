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


_RUN_RECORD_SINKS_REMOVE: list[Any] = []


def install_run_records(db: Any = None) -> tuple[Any, Any]:
    """Store run records in Mongo: one ``llm_usage`` document per model call
    (OBS-1, D-80) and one ``agent_transcripts`` document per agent loop run
    (OBS-2, D-81). Called once by each worker at startup; a second call
    replaces the first sinks. *db* defaults to the configured database.
    """
    from gotham.harness.tracing.transcripts import add_transcript_sink
    from gotham.harness.tracing.usage import add_usage_sink
    from gotham.infrastructure.config.settings import llm_prices
    from gotham.infrastructure.observability.usage_store import (
        MongoTranscriptSink,
        MongoUsageSink,
    )

    if db is None:
        from gotham.infrastructure.storage.mongo.client import get_database

        db = get_database()
    remove_run_records()
    usage_sink = MongoUsageSink(db, prices=llm_prices())
    transcript_sink = MongoTranscriptSink(db)
    _RUN_RECORD_SINKS_REMOVE.extend(
        [add_usage_sink(usage_sink), add_transcript_sink(transcript_sink)]
    )
    return usage_sink, transcript_sink


def remove_run_records() -> None:
    """Unregister the sinks ``install_run_records`` added."""
    while _RUN_RECORD_SINKS_REMOVE:
        _RUN_RECORD_SINKS_REMOVE.pop()()
