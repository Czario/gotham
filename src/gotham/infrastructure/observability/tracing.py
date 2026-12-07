"""OpenTelemetry tracing, enabled by a setting (OBS-5, D-108).

ADK already creates spans for agent runs, model calls and tool calls through
the global tracer provider; workers wrap each job in a ``gotham.job`` span
(``interface/workers/base.job_scope``). Until a provider is installed all of
these are no-ops.

``OTEL_TRACING=1`` makes :func:`install_tracing` (called once by each worker
at startup) install a provider that writes finished spans as JSON lines to
``OTEL_TRACES_FILE`` (default ``.filings_agent/traces.jsonl``), using only the
OpenTelemetry SDK that ADK already depends on.

TODO (cloud stage, vendor not chosen): an OTLP exporter to the chosen
backend instead of the local file.
"""

from __future__ import annotations

import atexit
import logging
from pathlib import Path
from typing import IO, Any, Optional

logger = logging.getLogger(__name__)

_INSTALLED: Optional[Any] = None


def _span_line(span: Any) -> str:
    return span.to_json(indent=None) + "\n"


def install_tracing(service: str, settings: Any = None) -> Optional[Any]:
    """Install the tracer provider when tracing is on; return it (or None).

    Idempotent: a second call returns the provider already installed.
    """
    global _INSTALLED
    if _INSTALLED is not None:
        return _INSTALLED
    if settings is None:
        from gotham.infrastructure.config.settings import Settings

        settings = Settings.from_env()
    if not settings.otel_tracing:
        return None

    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
    )

    path = Path(settings.otel_traces_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    out: IO[str] = path.open("a", encoding="utf-8")
    provider = TracerProvider(
        resource=Resource.create({"service.name": f"gotham-{service}"})
    )
    provider.add_span_processor(
        BatchSpanProcessor(ConsoleSpanExporter(out=out, formatter=_span_line))
    )
    trace.set_tracer_provider(provider)
    atexit.register(provider.shutdown)
    _INSTALLED = provider
    logger.info("OpenTelemetry tracing on: spans to %s", path)
    return provider
