"""E2E smoke: a 10-K/10-Q queue message routed through the XBRL worker.

Message → CIK resolution → per-job app settings (forms, mode, period, statement)
→ single-filing or latest-filing processing → app settings restored.
The SEC scraper app is a recorder; Redis is fakeredis.
"""

from __future__ import annotations

import pytest


class RecorderApp:
    def __init__(self, result=True):
        self.result = result
        self.progress = "original-progress"
        self.reload = self.replace = self.latest = self.no_new_concept = False
        self.target_forms = None
        self.target_fiscal_year = self.target_fiscal_quarter = self.target_statement = (
            None
        )
        self.seen = []

    def _snapshot(self, how, *args):
        self.seen.append(
            {
                "how": how,
                "args": args,
                "forms": self.target_forms,
                "replace": self.replace,
                "reload": self.reload,
                "latest": self.latest,
                "fy": self.target_fiscal_year,
                "fq": self.target_fiscal_quarter,
                "statement": self.target_statement,
                "no_new_concept": self.no_new_concept,
            }
        )

    def process_single_filing_from_url(self, cik, accession):
        self._snapshot("single", cik, accession)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    def process_multiple_companies(self, ciks, resume=True):
        self._snapshot("latest", tuple(ciks))
        return {ciks[0]: {"success": bool(self.result), "failed": 0}}


@pytest.fixture
def qw(monkeypatch, fake_redis):
    from gotham.infrastructure.storage.redis import progress as worker_progress
    from gotham.interface.workers import xbrl_worker as queue_worker

    monkeypatch.setattr(
        worker_progress.Redis,
        "from_url",
        staticmethod(lambda *a, **k: fake_redis),
        raising=False,
    )
    monkeypatch.setattr(
        queue_worker, "_update_load_request_status", lambda *a, **k: None
    )
    monkeypatch.setattr(
        queue_worker,
        "_resolve_cik_for_ticker",
        lambda t: "0000320193" if t == "AAPL" else None,
    )
    return queue_worker


def test_accession_job_runs_single_filing_with_job_settings(qw):
    app = RecorderApp()
    ok = qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000001",
            "ticker": "aapl",
            "filing_type": "10-Q",
            "accession_number": "0000320193-24-000081",
            "mode": "replace",
            "statement": "balance_sheet",
            "fiscal_year": "2024",
            "quarter": "3",
        },
    )
    assert ok is True
    seen = app.seen[0]
    assert seen["how"] == "single" and seen["args"][0] == "0000320193"
    assert seen["forms"] == ["10-Q", "10-Q/A"]
    assert seen["replace"] is True and seen["reload"] is True
    assert (seen["fy"], seen["fq"]) == (2024, "Q3")
    from tests.support.golden import assert_golden_json

    assert_golden_json(
        "e2e/xbrl_worker_job_settings.json",
        {k: v for k, v in seen.items() if k != "args"},
    )
    # settings restored after the job
    assert (app.replace, app.reload, app.target_forms, app.progress) == (
        False,
        False,
        None,
        "original-progress",
    )


def test_job_without_accession_processes_latest_filing(qw):
    app = RecorderApp()
    assert (
        qw._process_payload(
            app, {"load_request_id": "65f000000000000000000001", "ticker": "AAPL"}
        )
        is True
    )
    seen = app.seen[0]
    assert seen["how"] == "latest" and seen["latest"] is True
    assert seen["forms"] == ["10-K", "10-Q"]


def test_unresolvable_company_fails_without_processing(qw):
    app = RecorderApp()
    assert (
        qw._process_payload(
            app, {"load_request_id": "65f000000000000000000001", "ticker": "ZZZZ"}
        )
        is False
    )
    assert app.seen == []


def test_processing_exception_restores_app_and_propagates(qw):
    app = RecorderApp(result=RuntimeError("xbrl parse failed"))
    with pytest.raises(RuntimeError):
        qw._process_payload(
            app,
            {
                "load_request_id": "65f000000000000000000001",
                "ticker": "AAPL",
                "accession_number": "0000320193-24-000081",
                "mode": "replace",
            },
        )
    assert app.replace is False and app.progress == "original-progress"


def test_kb19_fixed_invalid_statement_leaves_the_shared_app_unchanged(qw):
    """KB-19 (D-114): the statement is validated before the long-lived app is
    changed, so a bad message cannot hand its progress manager / replace flag
    to the next job. It still fails with the same error."""
    app = RecorderApp()
    with pytest.raises(ValueError, match="Invalid statement type"):
        qw._process_payload(
            app,
            {
                "load_request_id": "65f000000000000000000001",
                "ticker": "AAPL",
                "mode": "replace",
                "statement": "balance sheet",
            },
        )
    assert app.seen == []
    assert app.progress == "original-progress"
    assert (app.replace, app.reload, app.target_statement, app.target_forms) == (
        False,
        False,
        None,
        None,
    )


def test_kb19_fixed_next_job_after_a_bad_statement_runs_with_its_own_settings(qw):
    app = RecorderApp()
    with pytest.raises(ValueError):
        qw._process_payload(
            app,
            {
                "ticker": "AAPL",
                "load_request_id": "65f000000000000000000001",
                "mode": "replace",
                "statement": "balance sheet",
            },
        )
    assert qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000002",
            "ticker": "AAPL",
            "accession_number": "0000320193-24-000081",
        },
    )
    (job,) = app.seen
    assert job["replace"] is False and job["reload"] is False
    assert app.progress == "original-progress"


@pytest.mark.parametrize(
    "form,expected",
    [
        ("10-K/10-Q", ["10-K", "10-Q"]),
        ("20-F", ["20-F", "20-F/A"]),
        ("10-K/A", ["10-K", "10-K/A"]),
        ("8-K", ["10-K", "10-Q", "20-F", "20-F/A"]),
        ("", ["10-K", "10-Q", "20-F", "20-F/A"]),
    ],
)
def test_form_routing(qw, form, expected):
    assert qw._target_forms_for_payload(form) == expected


def test_latest_flag_loads_only_the_latest_filing(qw):
    app = RecorderApp()
    qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000001",
            "ticker": "AAPL",
            "fiscal_year": "2024",
            "latest": True,
        },
    )
    assert app.seen[0]["latest"] is True
    assert app.latest is False  # restored after the job


def test_full_load_runs_no_revision_pass(qw, monkeypatch):
    """Filings load oldest first and record revisions as they load."""
    from gotham.application.normalization.revisions import backfill

    calls = []
    monkeypatch.setattr(
        backfill,
        "backfill_revised_values_for_company",
        lambda app, cik, ticker=None: calls.append((cik, ticker)) or {},
    )
    app = RecorderApp()
    qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000001",
            "ticker": "AAPL",
            "filing_type": "10-K/10-Q",
            "latest": False,
        },
    )
    seen = app.seen[0]
    assert seen["how"] == "latest" and seen["latest"] is False
    assert seen["forms"] == ["10-K", "10-Q"]
    assert calls == []


def test_latest_load_does_not_collect_revisions(qw, monkeypatch):
    from gotham.application.normalization.revisions import backfill

    calls = []
    monkeypatch.setattr(
        backfill,
        "backfill_revised_values_for_company",
        lambda app, cik, ticker=None: calls.append(cik) or {},
    )
    app = RecorderApp()
    qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000001",
            "ticker": "AAPL",
            "latest": True,
        },
    )
    assert calls == []


@pytest.mark.parametrize(
    ("latest", "fiscal_year", "expected"),
    [
        (None, None, True),
        (None, 2024, False),
        ("", 2024, False),
        ("true", None, True),
        ("0", None, False),
        (False, None, False),
        (True, 2024, True),
    ],
)
def test_latest_for_payload(qw, latest, fiscal_year, expected):
    assert qw._latest_for_payload({"latest": latest}, fiscal_year) is expected


class PartlyFailingApp(RecorderApp):
    def process_multiple_companies(self, ciks, resume=True):
        self._snapshot("latest", tuple(ciks))
        return {ciks[0]: {"success": True, "processed": 70, "skipped": 0, "failed": 3}}


def test_full_load_with_some_failed_filings_is_not_retried(qw, monkeypatch):
    from gotham.application.normalization.revisions import backfill

    monkeypatch.setattr(
        backfill,
        "backfill_revised_values_for_company",
        lambda app, cik, ticker=None: {},
    )
    payload = {
        "load_request_id": "65f000000000000000000001",
        "ticker": "AAPL",
        "latest": False,
    }
    assert qw._process_payload(PartlyFailingApp(), payload) is True


def test_latest_load_with_a_failed_filing_is_retried(qw):
    payload = {
        "load_request_id": "65f000000000000000000001",
        "ticker": "AAPL",
        "latest": True,
    }
    assert qw._process_payload(PartlyFailingApp(), payload) is False


def test_profile_only_refreshes_the_profile_and_loads_no_filing(qw, monkeypatch):
    from gotham.application.company_profile import agent as profile_agent

    calls = []

    def fake_refresh(cik, **kw):
        calls.append((cik, kw["mode"]))
        return {"cik": cik, "profile_version": 3, "changes_count": 2}

    monkeypatch.setattr(profile_agent, "refresh_company_profile", fake_refresh)
    monkeypatch.setattr(qw, "get_database", lambda: object())
    app = RecorderApp()
    app.html_download_path = None
    ok = qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000001",
            "ticker": "AAPL",
            "profile_only": True,
            "mode": "upsert",
        },
    )
    assert ok is True
    assert calls == [("0000320193", "upsert")]
    assert app.seen == []  # no filing was loaded
    assert app.progress == "original-progress"


def test_fill_revised_runs_the_revision_backfill_and_loads_no_filing(qw, monkeypatch):
    from gotham.application.normalization.revisions import backfill

    calls = []

    def fake_backfill(app, cik, ticker=""):
        calls.append((cik, ticker))
        return {"filings_scanned": 7, "revised_count": 4}

    monkeypatch.setattr(backfill, "backfill_revised_values_for_company", fake_backfill)
    app = RecorderApp()
    ok = qw._process_payload(
        app,
        {
            "load_request_id": "65f000000000000000000001",
            "ticker": "AAPL",
            "fill_revised": "true",
        },
    )
    assert ok is True
    assert calls == [("0000320193", "AAPL")]
    assert app.seen == []
    assert app.progress == "original-progress"


LEFT = [
    {
        "accession": "0001874178-24-000042",
        "form": "10-Q",
        "period": "FY2024 Q1",
        "reason": "the SEC did not answer (the XBRL could not be downloaded)",
    }
]


class LeftOverApp(RecorderApp):
    """A complete-history load where the SEC did not serve one filing."""

    def process_multiple_companies(self, ciks, resume=True):
        self._snapshot("latest", tuple(ciks))
        return {
            ciks[0]: {
                "success": True,
                "processed": 69,
                "skipped": 0,
                "failed": 1,
                "left": LEFT,
            }
        }


def test_filings_the_sec_did_not_serve_keep_the_job_open_and_are_remembered(qw):
    payload = {
        "load_request_id": "65f000000000000000000001",
        "ticker": "AAPL",
        "latest": False,
    }
    assert qw._process_payload(LeftOverApp(), payload) is False
    assert payload["resume_left"] is True
    assert payload["left_filings"] == ["0001874178-24-000042"]
    assert "FY2024 Q1 10-Q" in payload["last_error"]


def test_a_load_cut_off_by_a_limit_says_how_far_it_came(qw):
    class CutOffApp(RecorderApp):
        def process_multiple_companies(self, ciks, resume=True):
            left = [{**LEFT[0], "reason": "it took longer than the time limit"}]
            return {
                ciks[0]: {
                    "success": True,
                    "total_filings": 69,
                    "processed": 20,
                    "skipped": 1,
                    "failed": 48,
                    "left": left + LEFT,
                }
            }

    payload = {
        "load_request_id": "65f000000000000000000001",
        "ticker": "AAPL",
        "latest": False,
    }
    assert qw._process_payload(CutOffApp(), payload) is False
    assert payload["resume_left"] is True
    error = payload["last_error"]
    assert error.startswith("21 of 69 filings are loaded. 2 filings are still")
    assert "time limit" in error and "SEC did not answer" in error  # both reasons


def test_the_retry_loads_only_what_is_left_and_never_replaces_again(qw):
    app = LeftOverApp()
    payload = {
        "load_request_id": "65f000000000000000000001",
        "ticker": "AAPL",
        "latest": False,
        "mode": "replace",
        "replace": True,
        "resume_left": True,
        "attempts": 1,
    }
    qw._process_payload(app, payload)
    seen = app.seen[0]
    assert seen["replace"] is False and seen["reload"] is False


def test_left_text_names_the_filings_and_why(qw):
    text = qw._left_text(LEFT * 2)
    assert text.startswith("2 filings are still not loaded")
    assert "FY2024 Q1 10-Q" in text and "SEC did not answer" in text
    assert qw._left_text(LEFT).startswith("1 filing is still not loaded")


def test_nothing_new_text_says_nothing_was_written(qw):
    text = qw._nothing_new_text({"processed": 0, "skipped": 1, "failed": 0}, "1.7s")
    assert text and "already stored" in text and "no values were written" in text
    assert "Upsert" in text and "Replace" in text
    # a real save or a failure is not "nothing new"
    assert (
        qw._nothing_new_text({"processed": 1, "skipped": 0, "failed": 0}, "1s") is None
    )
    assert (
        qw._nothing_new_text({"processed": 0, "skipped": 1, "failed": 1}, "1s") is None
    )
    assert (
        qw._nothing_new_text({"processed": 0, "skipped": 0, "failed": 0}, "1s") is None
    )


def test_every_job_starts_with_the_apps_caches_reset(qw):
    class App(RecorderApp):
        resets = 0

        def reset_job_caches(self):
            self.resets += 1

    app = App()
    qw._process_payload(
        app, {"ticker": "AAPL", "load_request_id": "65f000000000000000000001"}
    )
    qw._process_payload(
        app, {"ticker": "AAPL", "load_request_id": "65f000000000000000000002"}
    )
    assert app.resets == 2
