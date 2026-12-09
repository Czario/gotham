"""A replace of a Q2/Q3 10-Q may delete first only when it keeps what the
quarter's cash flow is derived from: the earlier quarters of the fiscal year."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gotham.interface.cli.scraper_agent_write import AgentWriteMixin

Q3 = {"fiscal_year": 2026, "quarter": 3}
TEN_Q = {"form": "10-Q", "accessionNumber": "0001321655-26-000048"}


VERIFIED = {"sec_html_sign": {"fact_id": "f1"}}
UNVERIFIED = {"calculated": True}


class _Values:
    def __init__(self, stored_quarters, row):
        self.stored = set(stored_quarters)
        self.row = row

    def find(self, query, projection=None):
        q = query["reporting_period.quarter"]
        return [dict(self.row), dict(self.row)] if q in self.stored else []


def _app(stored_quarters, delete_filter, row=VERIFIED):
    return SimpleNamespace(
        _cv_quarterly_col=_Values(stored_quarters, row),
        _build_reload_filter=lambda cik, filing, form: delete_filter,
    )


def _kept(app, filing=TEN_Q, period=Q3):
    return AgentWriteMixin._year_to_date_inputs_kept(app, "0001321655", filing, period)


Q3_ONLY = {
    "cik": "0001321655",
    "reporting_period.fiscal_year": 2026,
    "reporting_period.quarter": 3,
    "form_type": "10-Q",
}


def test_kept_when_delete_is_this_quarter_and_earlier_quarters_are_stored():
    assert _kept(_app({1, 2}, Q3_ONLY))


@pytest.mark.parametrize("stored", [set(), {1}, {2}])
def test_not_kept_when_an_earlier_quarter_is_missing(stored):
    assert not _kept(_app(stored, Q3_ONLY))


def test_not_kept_when_earlier_quarters_are_unverified():
    # PLTR FY2026: Q1/Q2 rows predate the SEC gate, so Q3 would be withheld
    assert not _kept(_app({1, 2}, Q3_ONLY, row=UNVERIFIED))


def test_not_kept_when_delete_covers_the_whole_fiscal_year():
    whole_year = {k: v for k, v in Q3_ONLY.items() if k != "reporting_period.quarter"}
    assert not _kept(_app({1, 2}, whole_year))


def test_not_kept_when_delete_scope_is_unknown():
    assert not _kept(_app({1, 2}, None))


def test_not_year_to_date_for_q1_or_annual():
    app = _app({1, 2}, Q3_ONLY)
    assert not _kept(app, period={"fiscal_year": 2026, "quarter": 1})
    assert not _kept(app, filing={"form": "10-K"})


def test_full_filing_replace_excludes_cashflow_delete_when_prior_quarter_unverified():
    """When Q1 cashflow was skipped/unverified, a full-filing Q2/Q3 --replace
    excludes cashflow from the pre-write delete so income and balancesheet still
    replace cleanly without wiping existing cashflow rows."""
    deleted_calls = []

    class _FakeApp(AgentWriteMixin):
        reload = True
        replace = True
        target_statement = None
        _cv_quarterly_col = _Values(set(), VERIFIED)

        def _build_reload_filter(self, cik, filing, form):
            return dict(Q3_ONLY)

        def _delete_reload_data(
            self, cik, filing, *, force=False, exclude_statements=None
        ):
            deleted_calls.append(exclude_statements)

    app = _FakeApp()
    state = {"reporting_period": dict(Q3)}
    prepared = [
        ("income", {}),
        ("balancesheet", {}),
        ("cashflow", {}),
    ]
    app._apply_replacement_policy(
        state, "0001321655", TEN_Q["accessionNumber"], TEN_Q, prepared
    )

    assert state["year_to_date_inputs_kept"] is True
    state["pre_write_hook"]()
    assert deleted_calls == [("cashflow", "cash_flow")]


def test_cashflow_only_replace_keeps_year_to_date_guard_blocked_when_prior_missing():
    """A cashflow-only replace still reports year_to_date_inputs_kept=False so
    persist refuses to wipe cashflow when Q1 is missing."""

    class _FakeApp(AgentWriteMixin):
        reload = True
        replace = True
        target_statement = "cashflow"
        _cv_quarterly_col = _Values(set(), VERIFIED)

        def _build_reload_filter(self, cik, filing, form):
            return dict(Q3_ONLY)

        def _delete_reload_data(
            self, cik, filing, *, force=False, exclude_statements=None
        ):
            pass

    app = _FakeApp()
    state = {"reporting_period": dict(Q3)}
    app._apply_replacement_policy(
        state, "0001321655", TEN_Q["accessionNumber"], TEN_Q, [("cashflow", {})]
    )
    assert state["year_to_date_inputs_kept"] is False


def test_delete_reload_data_applies_exclude_statements_and_filing_skip_flag():
    """Covers ExistingDataMixin._delete_reload_data exclude_statements filter
    and FilingRunMixin.process_filing_with_full_data non-inline-XBRL skip branch."""
    from gotham.interface.cli.scraper_existing import ExistingFilingMixin
    from gotham.interface.cli.scraper_filing import FilingRunMixin

    ann_filters = []
    qtr_filters = []

    class _Col:
        def __init__(self, sink):
            self.sink = sink

        def delete_many(self, flt):
            self.sink.append(dict(flt))
            return SimpleNamespace(deleted_count=2)

    class _ExistingApp(ExistingFilingMixin):
        reload = True
        replace = True
        latest = False
        target_fiscal_year = None
        target_fiscal_quarter = None
        target_statement = None
        progress = SimpleNamespace(status=lambda _m: None)
        _cv_annual_col = _Col(ann_filters)
        _cv_quarterly_col = _Col(qtr_filters)

        def _build_reload_filter(self, cik, filing, form):
            return dict(Q3_ONLY)

    _ExistingApp()._delete_reload_data(
        "0001321655", TEN_Q, exclude_statements=("cashflow", "cash_flow")
    )
    assert qtr_filters == [
        {**Q3_ONLY, "statement_type": {"$nin": ["cashflow", "cash_flow"]}}
    ]

    class _FilingApp(FilingRunMixin):
        sec_client = SimpleNamespace(get_ticker_from_cik=lambda _c: "PLTR")
        current_company_data = None
        _presenter = None
        html_download_path = None
        progress = SimpleNamespace(status=lambda _m: None)
        _last_agent_outcome = {
            "status": "skipped",
            "reason": "not verifiable: no inline XBRL",
        }

        def _ensure_audit(self):
            pass

        def _format_filing_period(self, _f, _c):
            return "FY2020 Q3"

        def _build_sec_url(self, _c, _a):
            return "https://www.sec.gov/test"

        def _make_filing_id(self, _a):
            return "fid"

        def process_financial_statements_enhanced(self, *_a):
            return 0

    f_app = _FilingApp()
    res = f_app.process_filing_with_full_data(
        "0001321655",
        {"accessionNumber": "0001193125-20-292177", "form": "10-Q"},
    )
    assert res is False
    assert f_app._last_filing_skipped is True


def test_reload_filter_for_a_10q_amendment_is_scoped_to_its_quarter():
    """D-177: a 10-Q/A reload must not delete the whole fiscal year."""
    from gotham.interface.cli.scraper_existing import ExistingFilingMixin

    class _App(ExistingFilingMixin):
        current_company_data = {}

        def _get_authoritative_fiscal_year_end(self, _co):
            return "1231"

        def _get_authoritative_fiscal_year_convention(self, _co):
            return None

    flt = _App()._reload_period_filter({"reportDate": "2022-03-31"}, "10-Q/A")
    assert flt == {
        "reporting_period.fiscal_year": 2022,
        "reporting_period.quarter": 1,
    }
