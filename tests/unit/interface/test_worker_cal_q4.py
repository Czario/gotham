"""The admin's cal_q4 job runs --cal-q4 for the period and mode it carries (D-207)."""

import pytest

from gotham.interface.workers import xbrl_worker
from tests.unit.normalization.test_cal_q4 import CIK, FY, _db_same_tag, _q4, _value


class _Pub:
    def __init__(self):
        self.events = []

    def publish(self, *args, **kw):
        self.events.append(args)


def _run(monkeypatch, db, **payload):
    monkeypatch.setattr(xbrl_worker, "get_database", lambda: db)
    mode = payload.pop("mode", "default")
    return xbrl_worker._run_cal_q4(
        payload, cik=CIK, label="TEST", mode=mode, pub=_Pub()
    )


def test_one_period_and_mode_from_the_job(monkeypatch):
    db, q = _db_same_tag()
    _value(db, "quarterly", q, 99, 4)
    text = _run(monkeypatch, db, fiscal_year=FY, quarter="Q4", statement="in")
    assert "kept (already stored) 1" in text and _q4(db, q) == 99
    text = _run(monkeypatch, db, fiscal_year=FY, statement="in", mode="upsert")
    assert "updated 1" in text and _q4(db, q) == 25


def test_no_period_runs_every_year(monkeypatch):
    db, q = _db_same_tag()
    assert f"FY{FY}" in _run(monkeypatch, db) and _q4(db, q) == 25


def test_another_quarter_is_refused(monkeypatch):
    db, _ = _db_same_tag()
    with pytest.raises(ValueError, match="Q4 only"):
        _run(monkeypatch, db, fiscal_year=FY, quarter="Q2")


def test_the_admin_statement_codes_are_known():
    from gotham.domain.forms import canonicalize_statement_type

    assert [canonicalize_statement_type(c) for c in ("in", "bs", "cf")] == [
        "income",
        "balancesheet",
        "cashflow",
    ]
