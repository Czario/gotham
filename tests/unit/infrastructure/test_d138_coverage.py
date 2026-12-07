"""Tests for code F2 part 2 (D-138) moved or added."""

from __future__ import annotations

import logging
import logging.handlers
from types import SimpleNamespace

from gotham.application.normalization.restatements import evidence as ev
from gotham.infrastructure.observability.logging import LoggerConfig


def _close(logger: logging.Logger) -> None:
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


def test_performance_and_error_loggers_write_rotating_files(tmp_path):
    perf = LoggerConfig.setup_performance_logger(log_dir=str(tmp_path / "p"))
    err = LoggerConfig.setup_error_logger(log_dir=str(tmp_path / "e"))
    try:
        assert perf.level == logging.INFO and perf.propagate is False
        assert err.level == logging.ERROR and err.propagate is False
        assert any(
            isinstance(h, logging.handlers.RotatingFileHandler) for h in perf.handlers
        )
        assert list((tmp_path / "p").glob("performance_*.log"))
        assert list((tmp_path / "e").glob("errors_*.log"))
    finally:
        _close(perf)
        _close(err)


def test_evidence_fetch_without_a_gateway_makes_no_call_and_caches_nothing(
    monkeypatch,
):
    monkeypatch.setattr(ev, "_SEC_HTML_CACHE", {})
    assert ev._rate_limited_get("https://www.sec.gov/x") is None
    assert ev.fetch_sec_filing_html("1", "0000000001-24-000001", "a.htm") is None
    assert ev._SEC_HTML_CACHE == {}


def test_evidence_fetch_through_a_gateway(monkeypatch):
    monkeypatch.setattr(ev, "_SEC_HTML_CACHE", {})
    seen = []

    def get(url, headers=None, timeout=None):
        seen.append(url)
        if url.endswith("bad.htm"):
            raise ConnectionError("down")
        status = 404 if url.endswith("gone.htm") else 200
        return SimpleNamespace(status_code=status, text="<p>doc</p>")

    http = SimpleNamespace(get=get)
    assert ev._rate_limited_get("https://www.sec.gov/gone.htm", http=http) is None
    assert ev._rate_limited_get("https://www.sec.gov/bad.htm", http=http) is None
    html = ev.fetch_sec_filing_html("1", "0000000001-24-000001", "a.htm", http=http)
    assert html == "<p>doc</p>"
    assert seen[-1].endswith("/a.htm")


def test_filings_cli_builds_the_service_with_an_http_gateway(monkeypatch):
    from gotham.application.normalization import service as svc_mod
    from gotham.infrastructure.documents.http_gateway import RequestsHttpGateway
    from gotham.interface.cli import filings_cli

    built = {}

    class FakeService:
        def __init__(self, config, *, http=None):
            built.update(config=config, http=http)

    monkeypatch.setattr(svc_mod, "FinancialNormalizationService", FakeService)
    filings_cli._build_norm_service()
    assert isinstance(built["http"], RequestsHttpGateway)
