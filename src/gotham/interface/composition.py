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


__all__ = [
    "AppContainer",
    "build_container",
    "configure_logging",
    "install_runtime",
]


def install_runtime() -> None:
    """Install every adapter the application and harness reach through a
    slot (D-140): the agent loops' models, then each pipeline's runtime.

    Every entry point calls this before it runs a pipeline; calling it again
    re-installs the same wiring. Nothing here connects to a service: clients
    are made on first use.
    """
    from gotham.harness.loop.model import LoopModel, configure_loop_model
    from gotham.infrastructure.config import earnings as earnings_config
    from gotham.infrastructure.config import filings as filings_config
    from gotham.infrastructure.llm import factory

    def require_filings_model() -> None:
        filings_config.get_model_name(filings_config.LLM_PROVIDER.strip().lower())

    configure_loop_model(
        "earnings",
        LoopModel(
            settings=earnings_config,
            build_chat_llm=lambda **kw: factory.build_earnings_chat_llm(**kw),
        ),
    )
    configure_loop_model(
        "filings",
        LoopModel(
            settings=filings_config,
            build_chat_llm=lambda **kw: factory.build_filings_chat_llm(**kw),
            require_model=require_filings_model,
        ),
    )
    _install_guidance(filings_config)
    _install_earnings(earnings_config, factory)
    _install_filings(filings_config)
    _install_sec_sources()
    _install_normalization(factory)


def _install_earnings(earnings_config: Any, factory: Any) -> None:
    from gotham.application.earnings.runtime import EarningsRuntime, configure_earnings
    from gotham.infrastructure.documents.filing_documents import FilingDocuments
    from gotham.infrastructure.storage.mongo import earnings_guidance, earnings_values

    configure_earnings(
        EarningsRuntime(
            settings=earnings_config,
            # module adapters: their functions are looked up per call
            values=earnings_values,
            guidance=earnings_guidance,
            documents=FilingDocuments(),
            build_llm=lambda **kw: factory.build_earnings_llm(**kw),
        )
    )


def _install_filings(filings_config: Any) -> None:
    from gotham.application.filings.runtime import FilingsRuntime, configure_filings
    from gotham.infrastructure.config import mongodb
    from gotham.infrastructure.sec import submissions
    from gotham.infrastructure.storage.mongo import filings_guidance
    from gotham.infrastructure.xbrl import statement_processor

    configure_filings(
        FilingsRuntime(
            settings=filings_config,
            guidance=filings_guidance,
            database=lambda: mongodb.DatabaseConfig().get_database(),
            sec_client=lambda: submissions.SECAPIClient(),
            statement_processor=lambda: (
                statement_processor.EnhancedFinancialStatementProcessor()
            ),
        )
    )


def _install_normalization(factory: Any) -> None:
    from pymongo.errors import DuplicateKeyError

    from gotham.application.normalization.runtime import (
        NormalizationRuntime,
        configure_normalization,
    )
    from gotham.infrastructure.config import normalization as config
    from gotham.infrastructure.storage.mongo import normalization_repos as repos
    from gotham.infrastructure.storage.mongo import processing_tracker

    # each factory looks its class up per call, so it can be replaced
    configure_normalization(
        NormalizationRuntime(
            connect=lambda db: repos.DatabaseConnection(db),
            financial_repo=lambda conn: repos.FinancialStatementRepository(conn),
            filing_repo=lambda conn: repos.FilingRepository(conn),
            concept_repo=lambda conn, *a: repos.ConceptRepository(conn, *a),
            value_repo=lambda conn, *a: repos.ValueRepository(conn, *a),
            company_repo=lambda conn: repos.CompanyRepository(conn),
            tracker=lambda src, dst: processing_tracker.DatabaseTracker(src, dst),
            duplicate_key_error=DuplicateKeyError,
            sec_user_agent=lambda: config.sec_user_agent(),
            restatement_llm_verify_enabled=lambda: (
                config.restatement_llm_verify_enabled()
            ),
            build_llm=lambda **kw: factory.build_filings_llm(**kw),
        )
    )


def _install_sec_sources() -> None:
    from gotham.application.sec_sources import configure_sec_sources
    from gotham.infrastructure.verification.sec_sources import SecFilingSources

    configure_sec_sources(SecFilingSources())


def _install_guidance(filings_config: Any) -> None:
    from gotham.application.guidance.node import GuidanceRuntime, configure_guidance
    from gotham.infrastructure.documents import mda

    configure_guidance(
        GuidanceRuntime(
            settings=filings_config,
            # looked up per call, so the provider can be replaced at runtime
            mda_provider=lambda state: mda.default_mda_provider(state),
        )
    )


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
