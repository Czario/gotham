"""Unit tests for loading a specific statement for a specific quarter."""

from unittest.mock import MagicMock, patch
import pytest

from gotham.interface.cli.sec_scraper import (
    SECDataScraperApp,
    canonicalize_statement_type,
    normalize_quarter,
    create_load_statement_parser,
    load_statement_cli,
)


def test_canonicalize_statement_type_valid():
    assert canonicalize_statement_type("income") == "income"
    assert canonicalize_statement_type("income_statement") == "income"
    assert canonicalize_statement_type("income-statement") == "income"
    assert canonicalize_statement_type("is") == "income"

    assert canonicalize_statement_type("balance_sheet") == "balancesheet"
    assert canonicalize_statement_type("balancesheet") == "balancesheet"
    assert canonicalize_statement_type("balance-sheet") == "balancesheet"
    assert canonicalize_statement_type("bs") == "balancesheet"

    assert canonicalize_statement_type("cash_flow") == "cashflow"
    assert canonicalize_statement_type("cashflow") == "cashflow"
    assert canonicalize_statement_type("cash_flows") == "cashflow"
    assert canonicalize_statement_type("cf") == "cashflow"


def test_canonicalize_statement_type_invalid():
    with pytest.raises(ValueError, match="Invalid statement type"):
        canonicalize_statement_type("unsupported_stmt")


def test_normalize_quarter_valid():
    assert normalize_quarter("Q1") == "Q1"
    assert normalize_quarter("q1") == "Q1"
    assert normalize_quarter("1") == "Q1"
    assert normalize_quarter(1) == "Q1"

    assert normalize_quarter("Q2") == "Q2"
    assert normalize_quarter("q2") == "Q2"
    assert normalize_quarter("2") == "Q2"
    assert normalize_quarter(2) == "Q2"

    assert normalize_quarter("Q3") == "Q3"
    assert normalize_quarter("q3") == "Q3"
    assert normalize_quarter("3") == "Q3"
    assert normalize_quarter(3) == "Q3"

    assert normalize_quarter("Q4") == "Q4"
    assert normalize_quarter("q4") == "Q4"
    assert normalize_quarter("4") == "Q4"
    assert normalize_quarter(4) == "Q4"


def test_normalize_quarter_invalid():
    with pytest.raises(ValueError, match="Invalid fiscal quarter"):
        normalize_quarter("Q5")
    with pytest.raises(ValueError, match="Invalid fiscal quarter"):
        normalize_quarter("invalid")


def test_build_reload_filter_includes_target_statement():
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app.latest = False
    app.target_fiscal_year = 2023
    app.target_fiscal_quarter = "Q2"
    app.target_statement = "balancesheet"

    filing = {
        "form": "10-Q",
        "accessionNumber": "0000320193-23-000077",
        "reportDate": "2023-06-30",
    }
    reload_filter = app._build_reload_filter("0000320193", filing, "10-Q")

    assert reload_filter["cik"] == "0000320193"
    assert reload_filter["form_type"] == "10-Q"
    assert reload_filter["reporting_period.fiscal_year"] == 2023
    assert reload_filter["reporting_period.quarter"] == 2
    assert reload_filter["statement_type"] == "balancesheet"


def test_find_existing_filing_filters_by_statement():
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app.target_statement = "income"
    app.current_company_data = {"cik": "0000320193"}

    mock_annual_col = MagicMock()
    mock_quarterly_col = MagicMock()
    app._cv_annual_col = mock_annual_col
    app._cv_quarterly_col = mock_quarterly_col

    # Query with accession number
    filing = {
        "form": "10-Q",
        "accessionNumber": "0000320193-23-000077",
        "reportDate": "2023-06-30",
    }
    mock_annual_col.find_one.return_value = None
    mock_quarterly_col.find_one.return_value = {"_id": "found"}

    result = app._find_existing_filing("0000320193", filing)
    assert result == {"_id": "found"}

    # Verify statement_type was in the search filter
    called_filter = mock_annual_col.find_one.call_args[0][0]
    assert called_filter["statement_type"] == "income"
    assert called_filter["cik"] == "0000320193"


def test_delete_reload_data_with_statement_deletes_only_target_statement():
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app.reload = True
    app.latest = False
    app.target_fiscal_year = 2023
    app.target_fiscal_quarter = "Q2"
    app.target_statement = "cashflow"

    app._cv_annual_col = MagicMock()
    app._cv_quarterly_col = MagicMock()
    app._cv_annual_col.delete_many.return_value.deleted_count = 0
    app._cv_quarterly_col.delete_many.return_value.deleted_count = 5
    app.progress = MagicMock()

    filing_info = {
        "form": "10-Q",
        "accessionNumber": "0000320193-23-000077",
        "reportDate": "2023-06-30",
    }
    # When force=True, delete_many is executed
    app._delete_reload_data("0000320193", filing_info, force=True)

    expected_filter = {
        "cik": "0000320193",
        "reporting_period.fiscal_year": 2023,
        "reporting_period.quarter": 2,
        "form_type": "10-Q",
        "statement_type": "cashflow",
    }
    app._cv_annual_col.delete_many.assert_called_once_with(expected_filter)
    app._cv_quarterly_col.delete_many.assert_called_once_with(expected_filter)


def test_delete_reload_data_non_destructive_upsert():
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app.reload = True
    app.latest = False
    app.target_fiscal_year = 2023
    app.target_fiscal_quarter = "Q2"
    app.target_statement = "cashflow"

    app._cv_annual_col = MagicMock()
    app._cv_quarterly_col = MagicMock()
    app.progress = MagicMock()

    filing_info = {
        "form": "10-Q",
        "accessionNumber": "0000320193-23-000077",
        "reportDate": "2023-06-30",
    }
    # Standard reload (force=False) must NOT delete rows, but perform upsert
    app._delete_reload_data("0000320193", filing_info, force=False)

    app._cv_annual_col.delete_many.assert_not_called()
    app._cv_quarterly_col.delete_many.assert_not_called()
    app.progress.status.assert_called_once()
    assert "upserting existing rows" in app.progress.status.call_args[0][0]


def test_process_financial_statements_enhanced_filters_statement(tmp_path):
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app._audit_checked = True
    app._presenter = None
    app.reload = False
    app.target_statement = "balancesheet"
    app.current_company_data = {}
    app.current_company_doc = {}
    app.progress = MagicMock()
    app.html_download_path = str(tmp_path)
    html_folder = tmp_path / "TEST"
    html_folder.mkdir()
    cached_html = "<html><body>Cached SEC filing</body></html>"
    (html_folder / "0000320193-23-000077.htm").write_text(cached_html, encoding="utf-8")

    # XBRL data returns both income and balancesheet
    app.financial_processor = MagicMock()
    app.financial_processor.process_filing.return_value = {
        "statements": {
            "income": {"hierarchy": []},
            "balancesheet": {"hierarchy": []},
            "cashflow": {"hierarchy": []},
        },
        "reporting_period": {"fiscal_year": 2023, "quarter": 2},
        "html_content": "<html>stale in-memory HTML</html>",
    }
    app._extract_line_items_from_hierarchy = MagicMock(
        return_value=[{"concept": "Assets", "value": 100}]
    )
    app._validate_statement_has_data = MagicMock(return_value=True)
    app._extract_primary_period_string = MagicMock(return_value=None)
    app.financial_transformer = MagicMock()
    app.financial_transformer.transform_statement_data.return_value = {
        "statement_type": "balancesheet",
        "data": [],
    }

    app.sec_client = MagicMock()
    app.sec_client.get_ticker_from_cik.return_value = "TEST"

    captured_statements = []
    captured_html = []
    fake_graph = MagicMock()

    def _invoke(state):
        captured_statements.extend(
            [doc.get("statement_type") for doc in state.get("statement_docs", [])]
        )
        captured_html.append(state.get("html_text"))
        return {
            "status": "saved",
            "persist_receipt": {"statements_written": len(captured_statements)},
        }

    fake_graph.invoke.side_effect = _invoke
    app._build_filing_agent_graph = MagicMock(return_value=fake_graph)
    app._accumulate_for_quarterly = MagicMock()
    app._log_period_information = MagicMock()

    written = app.process_financial_statements_enhanced(
        "0000320193",
        "0000320193-23-000077",
        "filing-id",
        {"form": "10-Q", "reportDate": "2023-06-30"},
    )

    assert written == 1
    # Only balancesheet was processed and passed to the agent
    assert captured_statements == ["balancesheet"]
    assert captured_html == [cached_html]
    assert app.financial_transformer.transform_statement_data.call_count == 1
    call_args = app.financial_transformer.transform_statement_data.call_args[0]
    assert call_args[3] == "balancesheet"


def test_load_statement_parser():
    parser = create_load_statement_parser()
    args = parser.parse_args(
        [
            "--companies",
            "AAPL",
            "--fiscal-year",
            "2023",
            "--quarter",
            "Q2",
            "--statement",
            "balance_sheet",
            "--upsert",
        ]
    )
    assert args.companies == ["AAPL"]
    assert args.fiscal_year == 2023
    assert args.quarter == "Q2"
    assert args.statement == "balance_sheet"
    assert args.upsert is True


def test_load_statement_cli_delegates_to_main():
    with patch("gotham.interface.cli.sec_scraper.main") as mock_main:
        mock_main.return_value = 0
        ret = load_statement_cli(
            [
                "--company",
                "AAPL",
                "--year",
                "2023",
                "--quarter",
                "Q3",
                "--statement",
                "income",
                "--upsert",
            ]
        )
        assert ret == 0
        mock_main.assert_called_once_with(
            [
                "--companies",
                "AAPL",
                "--form",
                "10k-10q",
                "--fiscal-year",
                "2023",
                "--fiscal-quarter",
                "Q3",
                "--statement",
                "income",
                "--upsert",
            ]
        )


ACC = "0000320193-23-000077"
URL = "https://www.sec.gov/Archives/edgar/data/320193/000032019323000077/aapl-20230701.htm"


def _client(content="<html><body>Financial Report</body></html>"):
    from gotham.infrastructure.sec.submissions import SECAPIClient

    client = SECAPIClient.__new__(SECAPIClient)
    client.url_detector = MagicMock()
    client.url_detector.detect_filing_urls.return_value = {"html_url": URL}
    client.url_detector.download_file.return_value = (True, content, None)
    return client


def _download(client, tmp_path, reload=False):
    return client.download_html_filing(
        "0000320193", ACC, "2023-08-04", str(tmp_path), ticker="AAPL", reload=reload
    )


def _gz_text(path):
    import gzip

    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return fh.read()


def test_download_saves_only_the_compressed_filing(tmp_path):
    """Filings are stored as ``<accession>.html.gz`` only, never ``.htm`` (D-154)."""
    assert _download(_client(), tmp_path) is True
    folder = tmp_path / "AAPL"
    assert sorted(p.name for p in folder.iterdir()) == [f"{ACC}.html.gz"]
    assert _gz_text(folder / f"{ACC}.html.gz") == (
        "<html><body>Financial Report</body></html>"
    )


def test_an_existing_compressed_filing_is_not_downloaded_again(tmp_path):
    import gzip

    folder = tmp_path / "AAPL"
    folder.mkdir()
    with gzip.open(folder / f"{ACC}.html.gz", "wt", encoding="utf-8") as fh:
        fh.write("<html>Cached Filing</html>")
    client = _client()

    assert _download(client, tmp_path) is True
    client.url_detector.detect_filing_urls.assert_not_called()
    assert sorted(p.name for p in folder.iterdir()) == [f"{ACC}.html.gz"]


def test_a_legacy_htm_is_compressed_and_removed(tmp_path):
    folder = tmp_path / "AAPL"
    folder.mkdir()
    (folder / f"{ACC}.htm").write_text("<html>Existing</html>", encoding="utf-8")
    client = _client()

    assert _download(client, tmp_path) is True
    client.url_detector.detect_filing_urls.assert_not_called()
    assert sorted(p.name for p in folder.iterdir()) == [f"{ACC}.html.gz"]
    assert _gz_text(folder / f"{ACC}.html.gz") == "<html>Existing</html>"


def test_a_legacy_htm_next_to_the_compressed_filing_is_removed(tmp_path):
    import gzip

    folder = tmp_path / "AAPL"
    folder.mkdir()
    with gzip.open(folder / f"{ACC}.html.gz", "wt", encoding="utf-8") as fh:
        fh.write("<html>Cached</html>")
    (folder / f"{ACC}.htm").write_text("<html>Cached</html>", encoding="utf-8")

    assert _download(_client(), tmp_path) is True
    assert sorted(p.name for p in folder.iterdir()) == [f"{ACC}.html.gz"]


def test_an_empty_compressed_filing_is_downloaded_again(tmp_path):
    folder = tmp_path / "AAPL"
    folder.mkdir()
    (folder / f"{ACC}.html.gz").write_bytes(b"")
    client = _client("<html>Fresh</html>")

    assert _download(client, tmp_path) is True
    client.url_detector.detect_filing_urls.assert_called_once()
    assert _gz_text(folder / f"{ACC}.html.gz") == "<html>Fresh</html>"


def test_download_html_filing_reload_overwrites(tmp_path):
    import gzip

    folder = tmp_path / "AAPL"
    folder.mkdir()
    with gzip.open(folder / f"{ACC}.html.gz", "wt", encoding="utf-8") as fh:
        fh.write("Old")
    (folder / f"{ACC}.htm").write_text("Old", encoding="utf-8")
    client = _client("<html>Updated Filing</html>")

    assert _download(client, tmp_path, reload=True) is True
    client.url_detector.detect_filing_urls.assert_called_once()
    assert sorted(p.name for p in folder.iterdir()) == [f"{ACC}.html.gz"]
    assert _gz_text(folder / f"{ACC}.html.gz") == "<html>Updated Filing</html>"


def test_download_html_filing_preserves_cache_if_replace_fails(tmp_path, mocker):
    import gzip

    folder = tmp_path / "AAPL"
    folder.mkdir()
    cached = folder / f"{ACC}.html.gz"
    with gzip.open(cached, "wt", encoding="utf-8") as fh:
        fh.write("<html>Original</html>")
    mocker.patch(
        "gotham.infrastructure.sec.submissions.os.replace",
        side_effect=OSError("disk error"),
    )

    assert not _download(_client("<html>Updated</html>"), tmp_path, reload=True)
    assert _gz_text(cached) == "<html>Original</html>"
    assert list(folder.iterdir()) == [cached]


def test_the_compressed_filing_is_found_first(tmp_path):
    from gotham.infrastructure.documents.mda import find_local_html

    folder = tmp_path / "AAPL"
    folder.mkdir()
    (folder / f"{ACC}.htm").write_text("x", encoding="utf-8")
    (folder / f"{ACC}.html.gz").write_bytes(b"x")
    assert find_local_html(ACC, ticker="AAPL", html_dir=str(tmp_path)).name == (
        f"{ACC}.html.gz"
    )
