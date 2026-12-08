"""Every SEC document a pipeline reads is kept compressed for audit (D-155)."""

from __future__ import annotations

import gzip

import pytest

from gotham.infrastructure.documents import filing_store

ACC = "0001193125-24-012345"
URL = "https://www.sec.gov/Archives/edgar/data/1/000119312524012345/d123dex991.htm"


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_HTML_DOWNLOAD_PATH", str(tmp_path))
    monkeypatch.delenv("SEC_NO_DOWNLOAD_HTML", raising=False)
    return tmp_path


def test_a_document_is_stored_compressed_under_its_accession(base):
    filing_store.store_document("acme", ACC, URL, "<html>Press release</html>")
    path = base / "ACME" / f"{ACC}__d123dex991.html.gz"
    assert sorted(p.name for p in (base / "ACME").iterdir()) == [path.name]
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        assert fh.read() == "<html>Press release</html>"


def test_a_stored_document_is_read_back(base):
    assert filing_store.load_document("ACME", ACC, URL) is None
    filing_store.store_document("ACME", ACC, URL, "<html>Press release</html>")
    assert filing_store.load_document("ACME", ACC, URL) == "<html>Press release</html>"


def test_a_stored_document_is_never_overwritten(base):
    filing_store.store_document("ACME", ACC, URL, "<html>first</html>")
    filing_store.store_document("ACME", ACC, URL, "<html>second</html>")
    assert filing_store.load_document("ACME", ACC, URL) == "<html>first</html>"


@pytest.mark.parametrize(
    ("ticker", "accession"), [("", ACC), ("ACME", ""), ("ACME", None)]
)
def test_nothing_is_stored_without_ticker_and_accession(base, ticker, accession):
    filing_store.store_document(ticker, accession, URL, "<html>x</html>")
    assert filing_store.load_document(ticker, accession, URL) is None
    assert list(base.iterdir()) == []


def test_nothing_is_stored_when_downloads_are_off(tmp_path, monkeypatch):
    monkeypatch.delenv("SEC_HTML_DOWNLOAD_PATH", raising=False)
    monkeypatch.setenv("SEC_NO_DOWNLOAD_HTML", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    filing_store.store_document("ACME", ACC, URL, "<html>x</html>")
    assert filing_store.load_document("ACME", ACC, URL) is None
    assert not (tmp_path / "sec_html_filings").exists()


def test_odd_document_names_become_safe_file_names(base):
    url = "https://www.sec.gov/Archives/edgar/data/1/0001/ex 99.1 (final).htm?x=1"
    filing_store.store_document("ACME", ACC, url, "<html>x</html>")
    assert [p.name for p in (base / "ACME").iterdir()] == [
        f"{ACC}__ex_99.1__final_.html.gz"
    ]


def test_the_earnings_documents_adapter_stores_and_reads_back(base):
    from gotham.infrastructure.documents.filing_documents import FilingDocuments

    docs = FilingDocuments()
    assert docs.load_stored("ACME", ACC, URL) is None
    docs.store("ACME", ACC, URL, "<html>Press release</html>")
    assert docs.load_stored("ACME", ACC, URL) == "<html>Press release</html>"
