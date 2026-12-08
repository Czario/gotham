"""``--latest`` on a Q2/Q3 10-Q loads the missing earlier quarters first."""

from unittest.mock import MagicMock

from gotham.interface.cli.scraper_app import SECDataScraperApp


def _filing(accession, report_date, form="10-Q"):
    return {"accessionNumber": accession, "reportDate": report_date, "form": form}


Q1 = _filing("a1", "2025-12-27")
Q2 = _filing("a2", "2026-03-28")
Q3 = _filing("a3", "2026-06-27")


def _app(stored_quarters=()):
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app.target_statement = None
    app.target_fiscal_year = None
    app.target_fiscal_quarter = None
    app._cv_quarterly_col = MagicMock()
    app._cv_quarterly_col.find_one.side_effect = lambda query: (
        query["reporting_period.quarter"] in stored_quarters or None
    )
    app._get_authoritative_fiscal_year_end = lambda data: "0926"
    app._get_authoritative_fiscal_year_convention = lambda data: "end"
    return app


def _run(app, latest):
    out = app._ensure_prior_quarters_for_cashflow(
        "0000320193", [latest], [Q3, Q2, Q1], {}, latest=latest
    )
    return [f["accessionNumber"] for f in out]


def test_latest_q3_loads_q1_and_q2_first():
    assert _run(_app(), Q3) == ["a1", "a2", "a3"]


def test_only_missing_quarters_are_loaded():
    assert _run(_app(stored_quarters=(1,)), Q3) == ["a2", "a3"]


def test_q1_and_annual_filings_need_nothing():
    assert _run(_app(), Q1) == ["a1"]
    assert _run(_app(), _filing("k", "2025-09-27", form="10-K")) == ["k"]
    assert _run(_app(), _filing("bad", "not-a-date")) == ["bad"]


def test_process_company_latest_loads_the_earlier_quarters():
    app = _app()
    app.latest = True
    app.guidance_only = False
    app.reload = False
    app.start_year = 2025
    app.end_year = 2026
    app.target_forms = ["10-Q"]
    app._norm_service = None
    app._presenter = None
    app.db = MagicMock()
    app.progress = MagicMock()
    app.company_transformer = MagicMock()
    app.progress.label.return_value = "AAPL"
    app.sec_client = MagicMock()
    filings = [{**f, "filingDate": f["reportDate"]} for f in (Q3, Q2, Q1)]
    app.sec_client.get_company_submissions.return_value = ({"name": "A"}, filings)
    app._ensure_audit = MagicMock()
    app._format_filing_period = MagicMock(return_value="FY2026")
    app._record_filing_session = MagicMock()
    app._find_existing_filing = MagicMock(return_value=None)
    app.process_filing_with_full_data = MagicMock(return_value=True)
    app._run_company_agent_stage = MagicMock()

    result = app.process_company("0000320193")

    assert result["processed"] == 3
