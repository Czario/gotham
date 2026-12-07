"""OBS-5 (D-108): OpenTelemetry tracing, enabled by a setting.

``OTEL_TRACING=1`` installs a tracer provider at worker startup that writes
spans as JSON lines to ``OTEL_TRACES_FILE``. Each worker job is a
``gotham.job`` span; ADK's own agent/model/tool spans nest under it. Off by
default: nothing is installed and spans are no-ops.
"""

from __future__ import annotations

import json

import pytest
from opentelemetry import trace
from opentelemetry.util._once import Once

from gotham.infrastructure.observability import tracing


@pytest.fixture
def fresh_provider():
    """OpenTelemetry sets the global provider once per process; reset it."""
    saved = (trace._TRACER_PROVIDER, trace._TRACER_PROVIDER_SET_ONCE)
    trace._TRACER_PROVIDER = None
    trace._TRACER_PROVIDER_SET_ONCE = Once()
    tracing._INSTALLED = None
    yield
    provider = trace._TRACER_PROVIDER
    if provider is not None and hasattr(provider, "shutdown"):
        provider.shutdown()
    trace._TRACER_PROVIDER, trace._TRACER_PROVIDER_SET_ONCE = saved
    tracing._INSTALLED = None


def _spans(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def test_off_by_default_installs_nothing(fresh_provider, monkeypatch):
    monkeypatch.delenv("OTEL_TRACING", raising=False)
    assert tracing.install_tracing("xbrl-worker") is None
    assert trace._TRACER_PROVIDER is None


def test_settings_carry_the_tracing_switch(monkeypatch, tmp_path):
    from gotham.infrastructure.config.settings import Settings

    monkeypatch.delenv("OTEL_TRACING", raising=False)
    monkeypatch.delenv("OTEL_TRACES_FILE", raising=False)
    s = Settings.from_env()
    assert s.otel_tracing is False
    assert s.otel_traces_file == ".filings_agent/traces.jsonl"
    monkeypatch.setenv("OTEL_TRACING", "1")
    monkeypatch.setenv("OTEL_TRACES_FILE", str(tmp_path / "t.jsonl"))
    s = Settings.from_env()
    assert s.otel_tracing is True and s.otel_traces_file == str(tmp_path / "t.jsonl")


def test_a_job_and_adk_spans_go_to_the_traces_file(
    fresh_provider, monkeypatch, tmp_path
):
    from gotham.interface.workers.base import job_scope

    out = tmp_path / "traces.jsonl"
    monkeypatch.setenv("OTEL_TRACING", "1")
    monkeypatch.setenv("OTEL_TRACES_FILE", str(out))
    provider = tracing.install_tracing("xbrl-worker")
    assert provider is not None
    assert tracing.install_tracing("xbrl-worker") is provider  # idempotent

    attrs = {"ticker": "AAPL", "form": "10-K", "attempt": 1, "pipeline": "xbrl"}
    with job_scope(object(), "run-1", attributes=attrs):
        # what ADK does for an agent run / model call
        with trace.get_tracer("gcp.vertex.agent").start_as_current_span("call_llm"):
            pass
    provider.force_flush()

    spans = {s["name"]: s for s in _spans(out)}
    job, llm = spans["gotham.job"], spans["call_llm"]
    assert job["attributes"] == {
        "gotham.run_id": "run-1",
        "gotham.ticker": "AAPL",
        "gotham.form": "10-K",
        "gotham.attempt": 1,
        "gotham.pipeline": "xbrl",
    }
    assert llm["parent_id"] == job["context"]["span_id"]
    assert job["resource"]["attributes"]["service.name"] == "gotham-xbrl-worker"


def test_a_failed_job_span_records_the_error(fresh_provider, monkeypatch, tmp_path):
    from gotham.interface.workers.base import job_scope

    out = tmp_path / "traces.jsonl"
    monkeypatch.setenv("OTEL_TRACING", "1")
    monkeypatch.setenv("OTEL_TRACES_FILE", str(out))
    provider = tracing.install_tracing("earnings-worker")
    with pytest.raises(RuntimeError):
        with job_scope(object(), "run-2"):
            raise RuntimeError("kaput")
    provider.force_flush()
    (job,) = [s for s in _spans(out) if s["name"] == "gotham.job"]
    assert job["status"]["status_code"] == "ERROR"


def test_job_scope_without_tracing_still_works(fresh_provider, monkeypatch):
    from gotham.interface.workers.base import job_scope

    monkeypatch.delenv("OTEL_TRACING", raising=False)
    with job_scope(object(), "run-3", attributes={"ticker": "X"}):
        assert not trace.get_current_span().get_span_context().is_valid


@pytest.mark.parametrize(
    ("path", "service"),
    [
        ("src/gotham/interface/workers/earnings_worker.py", "earnings-worker"),
        ("src/gotham/interface/workers/xbrl_worker.py", "xbrl-worker"),
    ],
)
def test_both_workers_install_tracing_at_startup(path, service):
    from pathlib import Path

    assert f'install_tracing("{service}")' in Path(path).read_text()
