"""A filing the SEC did not serve is remembered, retried, and reported if left."""

from __future__ import annotations

from gotham.interface.cli.scraper_company import CompanyRunMixin
from gotham.interface.cli.scraper_filing import FilingRunMixin


class _Progress:
    def __init__(self):
        self.lines: list[str] = []

    def status(self, msg):
        self.lines.append(msg)

    error = status

    def set_status(self, msg):
        pass


class _App(CompanyRunMixin):
    """The company mixin with a scripted per-filing result."""

    def __init__(self, results):
        self.results = list(results)  # per call: "ok" | "skip" | "transient" | "hard"
        self.progress = _Progress()
        self.current_company_data = {}
        self.sessions: list[tuple] = []
        self._last_filing_skipped = False
        self._last_filing_transient = None

    def _format_filing_period(self, filing, company_data=None):
        return filing["period"]

    def _record_filing_session(self, cik, accession, outcome, **kw):
        self.sessions.append((accession, outcome))

    def process_filing_with_full_data(self, cik, filing):
        result = self.results.pop(0)
        self._last_filing_skipped = result == "skip"
        self._last_filing_transient = (
            "the SEC did not answer" if result == "transient" else None
        )
        return result == "ok"


F1 = {"accessionNumber": "0001-24-000001", "form": "10-Q", "period": "FY2024 Q1"}
F2 = {"accessionNumber": "0001-24-000002", "form": "10-K", "period": "FY2023 Annual"}


def _run(monkeypatch, results, pending):
    monkeypatch.setenv("FILING_RETRY_DELAY_S", "0")
    monkeypatch.setenv("FILING_RETRY_ROUNDS", "2")
    app = _App(results)
    out = app._retry_unloaded_filings("0000000001", "RIVN", pending)
    return app, out


def test_a_filing_that_loads_on_the_retry_is_saved_and_not_left(monkeypatch):
    app, out = _run(monkeypatch, ["ok"], [(F1, "the SEC did not answer")])
    assert out == {"saved": 1, "skipped": 0, "left": []}
    assert app.sessions == [("0001-24-000001", "saved")]
    assert any(
        "every filing that failed earlier is now loaded" in m
        for m in app.progress.lines
    )


def test_only_the_filings_still_failing_are_tried_in_the_next_round(monkeypatch):
    # round 1: F1 loads, F2 fails again; round 2: only F2 is tried, and loads
    app, out = _run(
        monkeypatch,
        ["ok", "transient", "ok"],
        [(F1, "x"), (F2, "x")],
    )
    assert out["saved"] == 2 and out["left"] == []
    assert app.results == []


def test_filings_still_not_loaded_are_reported_and_returned(monkeypatch):
    app, out = _run(monkeypatch, ["transient", "transient"], [(F1, "x")])
    assert out["saved"] == 0
    assert out["left"] == [
        {
            "accession": "0001-24-000001",
            "form": "10-Q",
            "period": "FY2024 Q1",
            "reason": "the SEC did not answer",
        }
    ]
    last = app.progress.lines[-1]
    assert "still not loaded" in last and "FY2024 Q1 10-Q" in last
    assert "Nothing was lost" in last


def test_a_filing_that_now_fails_for_a_real_reason_is_not_retried_again(monkeypatch):
    app, out = _run(monkeypatch, ["hard"], [(F1, "x")])
    assert out["left"] == [] and out["saved"] == 0
    assert app.results == []  # no second round


def test_no_rounds_means_the_filings_are_left_at_once(monkeypatch):
    monkeypatch.setenv("FILING_RETRY_ROUNDS", "0")
    app = _App([])
    out = app._retry_unloaded_filings(
        "0000000001", "RIVN", [(F1, "the SEC did not answer")]
    )
    assert len(out["left"]) == 1 and app.results == []


class _Processor:
    def __init__(self, outcome):
        self.last_outcome = outcome


class _Filing(FilingRunMixin):
    def __init__(self, outcome, agent=None):
        self.financial_processor = _Processor(outcome)
        self._last_agent_outcome = agent


def test_transient_reasons():
    for outcome in ("xbrl_unreachable", "xbrl_load_failed"):
        assert "SEC did not answer" in (
            _Filing(outcome)._transient_failure_reason() or ""
        )
    agent = {
        "status": "failed",
        "reason": "the filing HTML could not be downloaded - run again",
    }
    assert "could not be downloaded" in (
        _Filing("ok", agent)._transient_failure_reason() or ""
    )
    assert _Filing("no_statements")._transient_failure_reason() is None
    assert (
        _Filing(
            "ok", {"status": "failed", "reason": "boom"}
        )._transient_failure_reason()
        is None
    )
