"""D-166: only a filing with no XBRL on EDGAR may be read from its HTML.

A failed XBRL download (PLTR FY2021 Q2, TLS error) used to start the HTML
extraction agent, which replaced SEC's tagged facts with LLM-read values that
then failed the save check.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gotham.infrastructure.xbrl.statement_processor import (
    EnhancedFinancialStatementProcessor,
)
from gotham.interface.cli.scraper_statements import StatementMixin


def _scraper(outcome: str, result=None):
    scraper = object.__new__(StatementMixin)
    processor = SimpleNamespace(last_outcome="")

    def process_filing(*_a, **_k):
        processor.last_outcome = outcome
        return result

    processor.process_filing = process_filing
    scraper.financial_processor = processor
    scraper.progress = MagicMock()
    scraper._presenter = MagicMock()
    scraper._extract_statements_from_html = MagicMock(
        return_value={"statements": {"income": []}, "source": "html"}
    )
    return scraper


def test_no_xbrl_on_edgar_reads_the_html():
    scraper = _scraper("no_xbrl")
    out = scraper._extract_statements("1", "acc", {}, {})
    assert out == {"statements": {"income": []}, "source": "html"}
    scraper._extract_statements_from_html.assert_called_once()


@pytest.mark.parametrize(
    "outcome", ["xbrl_load_failed", "xbrl_unreachable", "no_statements", "error"]
)
def test_failed_xbrl_fails_the_filing_without_the_html_agent(outcome):
    scraper = _scraper(outcome)
    assert scraper._extract_statements("1", "acc", {}, {}) is None
    scraper._extract_statements_from_html.assert_not_called()
    step = scraper._presenter.step.call_args
    assert step.kwargs["ok"] is False
    assert "statement table" not in step.args[1]


def test_loaded_xbrl_is_used_as_is():
    data = {"statements": {"income": [1]}}
    scraper = _scraper("ok", data)
    assert scraper._extract_statements("1", "acc", {}, {}) is data
    scraper._extract_statements_from_html.assert_not_called()


def _processor():
    p = EnhancedFinancialStatementProcessor.__new__(EnhancedFinancialStatementProcessor)
    p.last_outcome = ""
    return p


def test_processor_says_when_edgar_has_no_xbrl(monkeypatch):
    p = _processor()
    monkeypatch.setattr(p, "_discover_xbrl_url", lambda *_a: None, raising=False)
    assert p.process_filing({"accessionNumber": "a"}, "1") is None
    assert p.last_outcome == "no_xbrl"


def test_processor_says_when_the_index_cannot_be_read(monkeypatch):
    p = _processor()

    def boom(*_a):
        raise OSError("certificate is not trusted")

    monkeypatch.setattr(p, "_discover_xbrl_url", boom, raising=False)
    assert p.process_filing({"accessionNumber": "a"}, "1") is None
    assert p.last_outcome == "xbrl_unreachable"
