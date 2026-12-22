"""The worker's time limit is per filing, and a cut-off load says so (D-248)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from gotham.harness.orchestration import deadline
from gotham.harness.orchestration.deadline import job_budget
from gotham.harness.tracing.usage import UsageRecord
from gotham.interface.cli.scraper_company import CompanyRunMixin


class _App(CompanyRunMixin):
    """A company load of *n* filings; ``work`` stands in for loading one."""

    def __init__(self, n, work, stored=()):
        filings = [
            {
                "accessionNumber": f"0001-24-{i:06d}",
                "form": "10-Q",
                "filingDate": f"2024-{i:02d}-01",
            }
            for i in range(1, n + 1)
        ]
        self.work, self.stored = work, set(stored)
        self.tried: list[str] = []
        self.stage_time_left = None
        self.db = self._norm_service = self._presenter = None
        self.latest = self.reload = self.guidance_only = False
        self.start_year, self.end_year = 2014, None
        self.target_fiscal_year = self.target_fiscal_quarter = None
        self.target_forms = ["10-Q"]
        self.html_download_path = None
        self.progress = MagicMock()
        self.progress.label.side_effect = lambda cik, ticker: ticker
        self.sec_client = MagicMock()
        self.sec_client.get_ticker_from_cik.return_value = "JPM"
        self.sec_client.get_company_submissions.return_value = (
            {"name": "JPM"},
            filings,
        )
        self.company_transformer = MagicMock()
        self._filings = filings

    def _ensure_audit(self):
        pass

    def _ensure_skipped_quarterly_cashflow_deaccumulated(self, *a):
        pass

    def _record_filing_session(self, *a, **kw):
        pass

    def _get_authoritative_fiscal_year_convention(self, company_data):
        return None

    def _sort_filings_oldest_first(self, filings, *a):
        return filings

    def _format_filing_period(self, filing, company_data=None):
        return "FY2024"

    def _find_existing_filing(self, cik, filing):
        return filing["accessionNumber"] in self.stored

    def _run_company_agent_stage(self, cik, ticker=""):
        budget = deadline.current_budget()
        self.stage_time_left = budget.remaining_s() if budget else None

    def process_filing_with_full_data(self, cik, filing):
        self._last_filing_transient = None
        self.tried.append(filing["accessionNumber"])
        self.work(len(self.tried))
        try:
            deadline.check_budget()
        except deadline.JobBudgetExceededError:
            return False  # as the filing agent does: the error is recorded, not raised
        return True


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(deadline.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        "gotham.interface.cli.scraper_company.time.sleep", lambda s: None
    )
    return now


def test_a_long_load_is_not_cut_off_by_the_limit_of_one_filing(clock):
    def work(_):
        clock[0] += 200.0

    app = _App(9, work)
    with job_budget(deadline_s=1000):
        out = app.process_company("19617")
    assert (out["processed"], out["failed"], out["left"]) == (9, 0, [])
    assert app.stage_time_left == 1000


def test_one_filing_over_the_limit_is_left_and_the_next_ones_still_load(clock):
    def work(n):
        clock[0] += 5000.0 if n == 2 else 10.0

    app = _App(4, work)
    with job_budget(deadline_s=1000):
        out = app.process_company("19617")
    assert (out["processed"], out["failed"]) == (3, 1)
    assert [x["accession"] for x in out["left"]] == ["0001-24-000002"]
    assert "longer than the time limit of 1000s" in out["left"][0]["reason"]
    assert len(app.tried) == 4  # not tried a second time in the same run


def test_a_spent_token_limit_stops_the_load_and_leaves_only_unstored_filings(clock):
    def work(_):
        deadline.charge(
            UsageRecord(
                run_id=None,
                agent="a",
                ticker=None,
                step=1,
                model="m",
                input_tokens=60,
                output_tokens=0,
                cached_tokens=0,
                latency_ms=1.0,
                ok=True,
                cost_usd=None,
            )
        )

    app = _App(5, work, stored=["0001-24-000005"])
    with job_budget(max_tokens=100):
        out = app.process_company("19617")
    assert len(app.tried) == 2  # nothing more is downloaded for nothing
    assert (out["processed"], out["skipped"], out["failed"]) == (1, 1, 3)
    assert [x["accession"][-1] for x in out["left"]] == ["2", "3", "4"]
    assert "token or cost limit" in out["left"][0]["reason"]
    assert "2 of 5" in app.progress.error.call_args.args[0]


def test_without_a_budget_a_failed_filing_is_not_left(clock):
    app = _App(2, lambda n: None)
    app.process_filing_with_full_data = lambda cik, filing: False
    out = app.process_company("19617")
    assert out["failed"] == 2 and out["left"] == []


@pytest.mark.parametrize("limit", ["time", "tokens"])
def test_a_limit_during_the_retry_round_leaves_the_filing(clock, monkeypatch, limit):
    monkeypatch.setenv("FILING_RETRY_DELAY_S", "0")

    def work(_):
        if limit == "time":
            clock[0] += 5000.0
        else:
            deadline.current_budget().tokens = 500

    app = _App(2, work)
    app.current_company_data = {}
    pending = [(f, "the SEC did not answer") for f in app._filings]
    with job_budget(deadline_s=1000, max_tokens=100):
        out = app._retry_unloaded_filings("19617", "JPM", pending)
    assert out["saved"] == 0 and len(out["left"]) == 2
    assert all("limit" in x["reason"] for x in out["left"])
    assert len(app.tried) == (2 if limit == "time" else 1)
