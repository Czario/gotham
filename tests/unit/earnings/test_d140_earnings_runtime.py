"""D-140: the earnings pipeline reaches documents, stores and settings
through the installed ``EarningsRuntime``; a fake runtime drives it here."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from gotham.application.earnings import runtime as rt_mod
from gotham.application.earnings.runtime import configure_earnings, runtime
from gotham.application.earnings.steps import fetch as fetch_step
from gotham.domain.errors import ConfigError

LONG = "Revenue grew. " * 40  # well over MIN_CONTENT_CHARS


class FakeDocs:
    MIN_CONTENT_CHARS = 200

    def __init__(self, pages=None, binaries=None, curl=None, browser=None):
        self.pages = pages or {}
        self.binaries = binaries or {}
        self.curl = curl or {}
        self.browser = browser or {}
        self.calls: list[tuple[str, str]] = []
        self.stored: dict[tuple[str, str, str], str] = {}

    def load_stored(self, ticker, accession, url):
        return self.stored.get((ticker, accession, url))

    def store(self, ticker, accession, url, text):
        self.calls.append(("store", url))
        self.stored.setdefault((ticker, accession, url), text)

    def is_sec_url(self, url):
        return "sec.gov" in url

    def get(self, url, sec=False):
        self.calls.append(("get", url))
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return SimpleNamespace(text=page)

    def get_binary(self, url, sec=False):
        self.calls.append(("get_binary", url))
        data = self.binaries.get(url, b"")
        if isinstance(data, Exception):
            raise data
        return SimpleNamespace(content=data)

    def fetch_binary_curl(self, url, sec=False):
        self.calls.append(("curl", url))
        return self.curl.get(url, b"")

    def fetch_binary(self, url):
        self.calls.append(("browser", url))
        return self.browser.get(url, b"")

    def fetch_page_js(self, url):
        self.calls.append(("js", url))
        return f"<html><body><p>{LONG}</p></body></html>"

    def strip_sgml_wrapper(self, text):
        return text


@pytest.fixture
def install(monkeypatch):
    """Install a runtime with fake documents and settings overrides."""
    base = runtime()

    def _install(docs, **settings):
        cfg = SimpleNamespace(
            **{
                name: getattr(base.settings, name)
                for name in ("FETCH_EXHIBIT_MAX_CHARS", "FETCH_TOTAL_MAX_CHARS")
            }
        )
        for k, v in settings.items():
            setattr(cfg, k, v)
        monkeypatch.setattr(rt_mod.RUNTIME, "_value", None)
        configure_earnings(dataclasses.replace(base, documents=docs, settings=cfg))
        return docs

    yield _install


def _state(url, *supplements):
    return {
        "ticker": "ACME",
        "discovered_file_url": url,
        "supplemental_file_urls": list(supplements),
    }


def test_short_non_sec_page_is_rendered_with_the_browser(install):
    docs = install(FakeDocs(pages={"https://ir.acme.com/pr.htm": "<p>tiny</p>"}))
    out = fetch_step.fetch_filing_node(_state("https://ir.acme.com/pr.htm"))
    assert ("js", "https://ir.acme.com/pr.htm") in docs.calls
    assert "Revenue grew." in out["raw_text"]


def test_exhibit_cap_truncates_and_total_budget_skips_the_rest(install):
    pages = {
        "https://www.sec.gov/a.htm": f"<p>{LONG}</p>",
        "https://www.sec.gov/b.htm": f"<p>{LONG}</p>",
    }
    install(
        FakeDocs(pages=pages), FETCH_EXHIBIT_MAX_CHARS=100, FETCH_TOTAL_MAX_CHARS=100
    )
    out = fetch_step.fetch_filing_node(
        _state("https://www.sec.gov/a.htm", "https://www.sec.gov/b.htm")
    )
    first, second = out["document_map"]
    assert first["truncated"] is True
    assert second["skipped"] is True


def test_pdf_falls_back_from_http_to_curl_to_browser(install, monkeypatch):
    url = "https://ir.acme.com/letter.pdf"
    docs = install(
        FakeDocs(
            binaries={url: RuntimeError("403")},
            curl={url: b"<html>not a pdf</html>"},
            browser={url: b"%PDF-1.7 ..."},
        )
    )
    monkeypatch.setattr(fetch_step, "_pdf_to_plain_text", lambda data: LONG)
    out = fetch_step.fetch_filing_node(_state(url))
    assert [c[0] for c in docs.calls] == ["get_binary", "curl", "browser"]
    assert "Revenue grew." in out["raw_text"]


def test_pdf_that_no_fetcher_returns_fails_with_the_first_error(install):
    url = "https://ir.acme.com/letter.pdf"
    install(FakeDocs(binaries={url: RuntimeError("403 forbidden")}))
    out = fetch_step.fetch_filing_node(_state(url))
    assert out["status"] == "failed"
    assert "403 forbidden" in out["error"]


def test_browser_bytes_that_are_not_a_pdf_fail(install):
    url = "https://ir.acme.com/letter.pdf"
    install(FakeDocs(browser={url: b"<html/>"}))
    out = fetch_step.fetch_filing_node(_state(url))
    assert out["status"] == "failed"
    assert "not a PDF" in out["error"]


def test_a_failing_supplement_is_skipped_not_fatal(install):
    pages = {
        "https://www.sec.gov/a.htm": f"<p>{LONG}</p>",
        "https://www.sec.gov/b.htm": RuntimeError("timeout"),
    }
    install(FakeDocs(pages=pages))
    out = fetch_step.fetch_filing_node(
        _state("https://www.sec.gov/a.htm", "https://www.sec.gov/b.htm")
    )
    assert out.get("status") != "failed"
    assert out["document_map"][1]["reason"].startswith("fetch failed: timeout")


def test_an_empty_supplement_is_skipped(install):
    pages = {
        "https://www.sec.gov/a.htm": f"<p>{LONG}</p>",
        "https://www.sec.gov/b.htm": "<html></html>",
    }
    install(FakeDocs(pages=pages))
    out = fetch_step.fetch_filing_node(
        _state("https://www.sec.gov/a.htm", "https://www.sec.gov/b.htm")
    )
    assert out["document_map"][1]["reason"] == "empty after text conversion"


def test_an_uninstalled_runtime_fails_loudly(monkeypatch):
    monkeypatch.setattr(rt_mod.RUNTIME, "_value", None)
    with pytest.raises(ConfigError, match="install_runtime"):
        runtime()


def test_split_member_label():
    from gotham.domain.concepts.labels import split_member_label

    assert split_member_label("Net sales\n\n\nus-gaap:ProductMember") == (
        "Net sales",
        "Product",
    )
    assert split_member_label("Gross  margin") == ("Gross margin", "")
    assert split_member_label("us-gaap:Revenues") == ("", "")
    assert split_member_label("") == ("", "")


def test_presenter_uninstall_clears_every_progress_callback():
    from gotham.harness.tracing import hooks
    from gotham.interface.cli.earnings_ui import RunPresenter

    hooks.set_call_callback(lambda *_: None)
    RunPresenter.uninstall()
    hooks.report_call("nothing listens")  # no callback left to raise


# ── indexer: the legacy list form and the routed-provider fallback ─────────


def test_indexer_parses_the_legacy_section_list():
    from gotham.application.earnings.agents.indexer import (
        _parse_index_json,
        format_section_index,
    )

    raw = (
        '{"coverage": "full", "summary": "8-K", "sections": ['
        '{"name": "income", "lines": [9, 3], "label": "Income", "scale": "Millions",'
        ' "currency": "usd"}, {"name": "bad", "lines": [0, 2]}, "junk",'
        ' {"name": "", "lines": [1, 2]}]}'
    )
    index = _parse_index_json(raw)
    assert index is not None
    assert index["sections"] == [
        {
            "name": "income",
            "lines": [3, 9],
            "label": "Income",
            "scale": "millions",
            "currency": "USD",
        }
    ]
    text = format_section_index(index)
    assert 'income "Income" lines 3-9 scale: millions currency: USD' in text
    assert _parse_index_json("[1, 2]") is None
    assert "(no sections identified)" in format_section_index({"sections": []})


def test_indexer_falls_back_to_the_default_provider(install, monkeypatch):
    from gotham.application.earnings.agents import indexer

    calls = []

    def build_llm(**kw):
        calls.append(kw)
        if kw.get("provider"):
            raise ValueError("no key for groq")
        return "default-llm"

    base = runtime()
    monkeypatch.setattr(rt_mod.RUNTIME, "_value", None)
    configure_earnings(
        dataclasses.replace(
            base,
            build_llm=build_llm,
            settings=SimpleNamespace(INDEX_LLM_PROVIDER="groq", INDEX_LLM_MODEL=""),
        )
    )
    assert indexer._build_indexer_llm() == "default-llm"
    assert calls[0]["provider"] == "groq" and "provider" not in calls[1]


# ── save_guidance: every non-saving outcome is reported, never raised ──────


def _guidance_state(**extra):
    return {
        "ticker": "ACME",
        "cik": "0000000001",
        "guidance_only": True,
        "guidance_records": [{"metric": "revenue"}],
        **extra,
    }


def _with_guidance_store(monkeypatch, store):
    base = runtime()
    monkeypatch.setattr(rt_mod.RUNTIME, "_value", None)
    configure_earnings(dataclasses.replace(base, guidance=store))


def test_save_guidance_without_cik_or_period(monkeypatch):
    from gotham.application.earnings.steps.save_guidance import save_guidance_node

    out = save_guidance_node(_guidance_state(cik=None))
    assert out["guidance_save"]["status"] == "no_cik"
    out = save_guidance_node(_guidance_state())
    assert out["guidance_save"]["status"] == "failed"
    assert "no valid detected period" in out["guidance_save"]["error"]


def test_save_guidance_upsert_and_scoring_failures(monkeypatch):
    from gotham.application.earnings.steps import save_guidance as sg

    period = object()
    monkeypatch.setattr(
        "gotham.domain.earnings.period.require_detected_period", lambda state: period
    )

    def boom(*a, **k):
        raise RuntimeError("db down")

    _with_guidance_store(
        monkeypatch,
        SimpleNamespace(upsert_guidance_records=boom, score_guidance_for_cik=boom),
    )
    out = sg.save_guidance_node(_guidance_state())
    assert out["guidance_save"] == {
        "status": "failed",
        "error": "upsert failed: db down",
    }

    _with_guidance_store(
        monkeypatch,
        SimpleNamespace(
            upsert_guidance_records=lambda *a, **k: {
                "upserted": 1,
                "skipped_manual": 0,
                "demoted": 0,
            },
            score_guidance_for_cik=boom,
        ),
    )
    out = sg.save_guidance_node(_guidance_state())
    assert out["guidance_save"]["status"] == "saved"
    assert out["guidance_save"]["score"] == {"status": "failed", "error": "db down"}


# ── load concepts: no company means a clear skip ───────────────────────────


def test_load_concepts_skips_without_a_company(monkeypatch):
    from gotham.application.earnings.steps.concepts import load_company_concepts_node

    def boom(ticker):
        raise RuntimeError("mongo unreachable")

    base = runtime()
    for lookup, expected in (
        (boom, "lookup failed"),
        (lambda t: None, "in normalize_data"),
    ):
        monkeypatch.setattr(rt_mod.RUNTIME, "_value", None)
        configure_earnings(
            dataclasses.replace(
                base, values=SimpleNamespace(get_company_by_ticker=lookup)
            )
        )
        out = load_company_concepts_node({"ticker": "ACME"})
        assert out["status"] == "skipped" and expected in out["error"]


def test_extraction_node_fails_fast_without_concepts_or_text():
    from gotham.application.earnings.agents.extraction import (
        _hint_covers_targets,
        agent_document_pipeline_node,
    )

    out = agent_document_pipeline_node({"ticker": "ACME", "target_concepts": []})
    assert out["error"] == "No target concepts for ACME"
    out = agent_document_pipeline_node(
        {"ticker": "ACME", "target_concepts": [{"id": "x"}], "raw_text": ""}
    )
    assert out["error"].startswith("No document text")
    hint = {"income": True, "balance_sheet": True, "cash_flow": False}
    assert _hint_covers_targets(hint, ["income", "balancesheet"]) is True
    assert _hint_covers_targets(hint, ["income", "cashflow"]) is False
    assert _hint_covers_targets({"income": True}, ["balancesheet"]) is False
    assert _hint_covers_targets({}, ["income"]) is False


# ── every SEC document read is kept for audit (D-155) ───────────────────────

SEC_URL = "https://www.sec.gov/Archives/edgar/data/1/0001/ex991.htm"


def _filing_state(url, accession="0001193125-24-012345"):
    return {**_state(url), "accession_number": accession}


def test_a_fetched_sec_document_is_stored(install):
    docs = install(FakeDocs(pages={SEC_URL: f"<p>{LONG}</p>"}))
    fetch_step.fetch_filing_node(_filing_state(SEC_URL))
    assert docs.stored == {("ACME", "0001193125-24-012345", SEC_URL): f"<p>{LONG}</p>"}


def test_a_stored_sec_document_is_not_downloaded_again(install):
    docs = install(FakeDocs(pages={}))
    docs.stored[("ACME", "0001193125-24-012345", SEC_URL)] = f"<p>{LONG}</p>"
    out = fetch_step.fetch_filing_node(_filing_state(SEC_URL))
    assert docs.calls == []
    assert "Revenue grew." in out["raw_text"]


def test_a_non_sec_page_is_not_stored(install):
    url = "https://ir.acme.com/pr.htm"
    docs = install(FakeDocs(pages={url: f"<p>{LONG}</p>"}))
    fetch_step.fetch_filing_node(_filing_state(url))
    assert docs.stored == {}
