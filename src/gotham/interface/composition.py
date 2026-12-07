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
    ``SEC_HTML_DOWNLOAD_PATH``; ``http``: the ``HttpGateway`` adapter. Read
    on each call.
    """
    from gotham.infrastructure.documents.http_gateway import RequestsHttpGateway

    return {
        "user_agent": sec_user_agent(),
        "html_dir": html_dir or env_str("SEC_HTML_DOWNLOAD_PATH") or None,
        # F2 (D-137): the profile code reaches HTTP through this port
        "http": RequestsHttpGateway(),
    }


_RUN_RECORD_SINKS_REMOVE: list[Any] = []


def check_agent_provider(profile: str) -> str:
    """Refuse to start a worker whose provider cannot run the agent loops
    (HAR-16, D-93)."""
    from gotham.infrastructure.llm.factory import require_agent_provider

    return require_agent_provider(profile)  # type: ignore[arg-type]


def install_run_records(db: Any = None) -> tuple[Any, Any]:
    """Store run records in Mongo: one ``llm_usage`` document per model call
    (OBS-1, D-80), one ``agent_transcripts`` document per agent loop run
    (OBS-2, D-81) and one ``agent_failures`` document per degraded failure
    (HAR-10, D-90). Called once by each worker at startup; a second call
    replaces the first sinks. *db* defaults to the configured database.
    """
    from gotham.harness.tracing.failures import add_failure_sink
    from gotham.harness.tracing.transcripts import add_transcript_sink
    from gotham.harness.tracing.usage import add_usage_sink
    from gotham.infrastructure.config.settings import llm_prices
    from gotham.infrastructure.observability.usage_store import (
        MongoFailureSink,
        MongoTranscriptSink,
        MongoUsageSink,
    )

    if db is None:
        from gotham.infrastructure.storage.mongo.client import get_database

        db = get_database()
    remove_run_records()
    global _RUN_STORE
    from gotham.infrastructure.observability.run_store import MongoRunStore

    _RUN_STORE = MongoRunStore(db)  # OBS-3: pipeline_runs
    usage_sink = MongoUsageSink(db, prices=llm_prices())
    transcript_sink = MongoTranscriptSink(db)
    _RUN_RECORD_SINKS_REMOVE.extend(
        [
            add_usage_sink(usage_sink),
            add_transcript_sink(transcript_sink),
            add_failure_sink(MongoFailureSink(db)),  # HAR-10: agent_failures
        ]
    )
    return usage_sink, transcript_sink


def remove_run_records() -> None:
    """Unregister the sinks ``install_run_records`` added."""
    global _RUN_STORE
    _RUN_STORE = None
    while _RUN_RECORD_SINKS_REMOVE:
        _RUN_RECORD_SINKS_REMOVE.pop()()


_RUN_STORE: Any = None


def store_run(record: dict[str, Any]) -> None:
    """Write a job's run record (OBS-3, D-82); never raises.

    Without ``install_run_records`` (CLIs, tests) the record is logged at DEBUG.
    """
    import logging

    log = logging.getLogger(__name__)
    if _RUN_STORE is None:
        log.debug("run record %s", record)
        return
    try:
        _RUN_STORE.insert(record)
    except Exception as exc:  # noqa: BLE001 — a run record never fails a job
        log.warning("run record not stored for %s: %s", record.get("ticker"), exc)


def install_tracing(service: str) -> Any:
    """Install OpenTelemetry tracing when ``OTEL_TRACING`` is on (OBS-5,
    D-108). Called once by each worker at startup."""
    from gotham.infrastructure.observability.tracing import (
        install_tracing as install,
    )

    return install(service)


def install_company_lock(client: Any = None) -> None:
    """Make every company write phase take a Redis lease (CONC-1a, D-102), so
    workers in separate processes never write one company at the same time.
    Called once by each worker at startup; *client* defaults to ``REDIS_URL``.
    """
    from gotham.application.company_lock import configure_company_lock
    from gotham.infrastructure.storage.redis.locks import RedisCompanyLock

    if client is None:
        from gotham.infrastructure.storage.redis.client import get_redis_client

        client = get_redis_client()
    configure_company_lock(RedisCompanyLock(client))
