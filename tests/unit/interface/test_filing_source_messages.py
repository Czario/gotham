"""D-172: where a filing's numbers come from is said in the CLI and worker logs."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gotham.harness.tracing.hooks import SOURCE_LOGGER_NAME, report_source
from gotham.interface.cli.cli_setup import _SourceLineHandler, show_source_lines
from gotham.interface.cli.scraper_statements import StatementMixin


@pytest.fixture
def printed():
    """The console lines the CLI prints for ``filing.source``."""
    lines: list[str] = []
    progress = SimpleNamespace(status=lines.append)
    show_source_lines(progress)  # type: ignore[arg-type]
    yield lines
    source = logging.getLogger(SOURCE_LOGGER_NAME)
    for h in [h for h in source.handlers if isinstance(h, _SourceLineHandler)]:
        source.removeHandler(h)


def _scraper(outcome, result=None, html=None):
    scraper = object.__new__(StatementMixin)
    processor = SimpleNamespace(last_outcome="")

    def process_filing(*_a, **_k):
        processor.last_outcome = outcome
        return result

    processor.process_filing = process_filing
    scraper.financial_processor = processor
    scraper.progress = MagicMock()
    scraper._presenter = MagicMock()
    scraper._extract_statements_from_html = MagicMock(return_value=html)
    return scraper


def _source_lines(caplog):
    return [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if r.name == SOURCE_LOGGER_NAME
    ]


def test_report_source_logs_and_prints_one_line(caplog, printed):
    with caplog.at_level(logging.INFO, logger=SOURCE_LOGGER_NAME):
        report_source("acc: hello", level=logging.WARNING)
    assert _source_lines(caplog) == [("WARNING", "acc: hello")]
    assert printed == ["  ⚠ [source]  acc: hello"]


def test_setting_up_twice_prints_each_line_once(printed):
    show_source_lines(SimpleNamespace(status=printed.append))  # type: ignore[arg-type]
    report_source("acc: once")
    assert printed == ["  [source]  acc: once"]


def test_no_xbrl_says_the_html_is_read_and_what_came_back(caplog, printed):
    html = {"statements": {"income": [1, 2], "cashflow": [3]}}
    with caplog.at_level(logging.INFO, logger=SOURCE_LOGGER_NAME):
        _scraper("no_xbrl", html=html)._extract_statements("1", "acc-1", {}, {})
    lines = _source_lines(caplog)
    assert lines[0][0] == "WARNING"
    assert "no XBRL on EDGAR" in lines[0][1] and "HTML" in lines[0][1]
    assert "HTML extraction read 2 statement(s): income 2, cashflow 1" in lines[1][1]
    assert printed[0].startswith("  ⚠ [source]  acc-1: no XBRL on EDGAR")
    assert printed[1].startswith("  [source]  acc-1: HTML extraction read")


def test_no_xbrl_and_nothing_in_the_html_is_an_error(caplog, printed):
    with caplog.at_level(logging.INFO, logger=SOURCE_LOGGER_NAME):
        assert _scraper("no_xbrl")._extract_statements("1", "acc", {}, {}) is None
    assert _source_lines(caplog)[-1][0] == "ERROR"
    assert "not saved" in _source_lines(caplog)[-1][1]


def test_failed_xbrl_says_why_and_that_html_is_not_used(caplog, printed):
    with caplog.at_level(logging.INFO, logger=SOURCE_LOGGER_NAME):
        _scraper("xbrl_load_failed")._extract_statements("1", "acc", {}, {})
    level, text = _source_lines(caplog)[-1]
    assert level == "ERROR"
    assert "could not be downloaded or parsed" in text
    assert "not reading the HTML" in text


def test_loaded_xbrl_says_so(caplog, printed):
    data = {"statements": {"income": [1]}}
    with caplog.at_level(logging.INFO, logger=SOURCE_LOGGER_NAME):
        _scraper("ok", data)._extract_statements("1", "acc", {}, {})
    assert _source_lines(caplog) == [
        (
            "INFO",
            "acc: XBRL found - read 1 statement(s): income 1 lines from SEC's tagged data",
        )
    ]


def test_the_worker_log_shows_source_lines():
    """The worker's root logger is at WARNING; the source logger is raised to INFO."""
    import inspect

    from gotham.interface.workers import xbrl_worker

    assert 'getLogger("filing.source").setLevel(logging.INFO)' in inspect.getsource(
        xbrl_worker.main
    )
