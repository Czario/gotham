"""Every stored value has its source filing kept for audit (D-156)."""

from __future__ import annotations

import gzip

import mongomock
import pytest

from gotham.infrastructure.documents import value_filings

CIK = "0000000042"
TENK = "0000000042-24-000001"
OLD = "0000000042-23-000001"
EIGHTK = "0000000042-24-000009"


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_HTML_DOWNLOAD_PATH", str(tmp_path))
    monkeypatch.delenv("SEC_NO_DOWNLOAD_HTML", raising=False)
    monkeypatch.setattr(value_filings, "_default_exhibits", lambda cik, acc: [])
    return tmp_path


@pytest.fixture
def db():
    d = mongomock.MongoClient().db
    d.concept_values_annual.insert_many(
        [
            {
                "cik": CIK,
                "accession_number": TENK + "-xbrl",
                "as_reported": {"accession_number": OLD},
                "revisions": [{"accession_number": OLD}, {"accession_number": TENK}],
            },
            {"cik": "42", "accession_number": TENK},
            {"cik": "0000000099", "accession_number": "0000000099-24-000001"},
        ]
    )
    d.concept_values_quarterly.insert_one(
        {"cik": CIK, "accession_number": EIGHTK, "earning_data": True}
    )
    d.guidance_values.insert_one({"cik": CIK, "accession_number": EIGHTK})
    return d


def _write(path, text="<html>x</html>"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(text)


class FakeSec:
    def __init__(self, base, *, fail=()):
        self.base = base
        self.fail = set(fail)
        self.primary: list[str] = []

    def submission_index(self, cik):
        return [
            {"accession": TENK, "form": "10-K", "filingDate": "2024-02-01"},
            {"accession": OLD, "form": "10-K", "filingDate": "2023-02-01"},
            {"accession": EIGHTK, "form": "8-K", "filingDate": "2024-04-30"},
        ]

    def download_html_filing(self, cik, acc, filing_date, path, ticker, reload=False):
        self.primary.append(acc)
        if acc in self.fail:
            return False
        _write(self.base / ticker.upper() / f"{acc}.html.gz")
        return True


def test_every_accession_a_value_cites_is_collected(db):
    assert value_filings.value_accessions(db, CIK) == {TENK, OLD, EIGHTK}


def test_missing_filings_are_downloaded_and_stored_ones_skipped(db, base):
    _write(base / "ACME" / f"{OLD}.html.gz")
    sec = FakeSec(base)
    exhibits = {
        EIGHTK: [{"url": "https://www.sec.gov/Archives/x/d1dex991.htm"}],
    }
    res = value_filings.ensure_value_filings(
        db,
        sec,
        CIK,
        "acme",
        exhibits_for=lambda cik, acc: exhibits.get(acc, []),
        fetch=lambda url: "<html>press release</html>",
    )
    assert sec.primary == [TENK]
    assert (base / "ACME" / f"{EIGHTK}__d1dex991.html.gz").exists()
    assert res == {"checked": 3, "already_stored": 1, "stored": 2, "missing": []}


def test_a_filing_that_cannot_be_stored_is_reported(db, base):
    sec = FakeSec(base, fail={TENK, OLD, EIGHTK})
    res = value_filings.ensure_value_filings(
        db,
        sec,
        CIK,
        "ACME",
        exhibits_for=lambda cik, acc: [],
        fetch=lambda url: None,
    )
    assert res["missing"] == sorted([TENK, OLD, EIGHTK])
    assert res["stored"] == 0


def test_an_empty_stored_file_does_not_count(db, base):
    p = base / "ACME" / f"{OLD}.html.gz"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"")
    assert not value_filings.is_stored("ACME", OLD, base)
    _write(base / "ACME" / f"{EIGHTK}__ex99.html.gz")
    assert value_filings.is_stored("ACME", EIGHTK, base)


def test_nothing_is_done_when_downloads_are_off(db, base, monkeypatch):
    monkeypatch.setenv("SEC_NO_DOWNLOAD_HTML", "1")
    sec = FakeSec(base)
    res = value_filings.ensure_value_filings(db, sec, CIK, "ACME")
    assert res == {"checked": 0, "already_stored": 0, "stored": 0, "missing": []}
    assert sec.primary == []


class _Tickers(FakeSec):
    def get_ticker_from_cik(self, cik):
        return "ACME" if cik == CIK else None


def test_backfill_counts_then_stores(db, base, capsys):
    from gotham.interface.scripts import store_value_filings as script

    assert script.value_ciks(db) == [CIK, "0000000099"]
    sec = _Tickers(base)
    dry = script.run(db, sec, [CIK], apply=False)
    assert dry["missing"] == 3 and sec.primary == []
    done = script.run(db, sec, [CIK], apply=True)
    assert done["stored"] == 3 and done["missing"] == 0
    again = script.run(db, sec, [CIK], apply=False)
    assert again["missing"] == 0 and again["already_stored"] == 3


def test_after_load_hook_stores_and_reports(db, base, capsys):
    from gotham.interface.cli.cli_runs import store_value_filings_after_load

    sec = _Tickers(base, fail={OLD})
    assert store_value_filings_after_load(db, sec, CIK, "acme", dry_run=True) == {}
    res = store_value_filings_after_load(db, sec, CIK, "acme")
    assert res["missing"] == [OLD]
    out = capsys.readouterr().out
    assert "2 cited filing(s) stored" in out and OLD in out


def test_after_load_hook_never_fails_the_load(base):
    from gotham.interface.cli.cli_runs import store_value_filings_after_load

    class Broken:
        def get_ticker_from_cik(self, cik):
            raise RuntimeError("down")

    assert store_value_filings_after_load(object(), Broken(), CIK, "ACME") == {}
