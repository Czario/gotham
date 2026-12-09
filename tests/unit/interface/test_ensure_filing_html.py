"""The normal load never relies on a local copy: a missing page is downloaded."""

from __future__ import annotations

import gzip

from gotham.interface.cli.scraper_statements import StatementMixin


class _Client:
    def __init__(self, write: bool):
        self.write = write
        self.downloads: list[tuple] = []

    def get_ticker_from_cik(self, cik):
        return "TST"

    def download_html_filing(self, cik, accession, date, dest, ticker, reload=False):
        self.downloads.append((accession, date, ticker))
        if self.write:
            folder = __import__("pathlib").Path(dest) / ticker
            folder.mkdir(parents=True, exist_ok=True)
            with gzip.open(folder / f"{accession}.html.gz", "wt") as fh:
                fh.write("<html><body>filing</body></html>")
        return self.write


def _mixin(tmp_path, client):
    m = StatementMixin.__new__(StatementMixin)
    m.sec_client = client
    m.html_download_path = str(tmp_path)
    return m


def test_a_missing_page_is_downloaded(tmp_path):
    client = _Client(write=True)
    path = _mixin(tmp_path, client)._ensure_filing_html(
        "0000000001", "0000000001-24-000001", {"filingDate": "2024-02-01"}
    )
    assert path is not None and path.exists()
    assert client.downloads == [("0000000001-24-000001", "2024-02-01", "TST")]


def test_a_cached_page_is_not_downloaded_again(tmp_path):
    client = _Client(write=True)
    m = _mixin(tmp_path, client)
    info = {"filingDate": "2024-02-01"}
    m._ensure_filing_html("0000000001", "0000000001-24-000001", info)
    m._ensure_filing_html("0000000001", "0000000001-24-000001", info)
    assert len(client.downloads) == 1


def test_a_failed_download_returns_none(tmp_path):
    client = _Client(write=False)
    assert (
        _mixin(tmp_path, client)._ensure_filing_html(
            "0000000001", "0000000001-24-000001", {"filingDate": "2024-02-01"}
        )
        is None
    )
