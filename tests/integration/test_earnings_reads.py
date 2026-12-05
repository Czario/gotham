"""Integration (mongomock): earnings period lookups and the earnings collection.

Pins current read semantics used before every 8-K save: is the period already
stored, does official XBRL data exist (8-K must not overwrite it), which
concepts were recently valued, and how a period start date is derived.
"""

from __future__ import annotations

from datetime import date

import mongomock
import pytest
from bson import ObjectId

from gotham.application.earnings.agents.period import DetectedPeriod

CIK = "0000000001"


def _q(label="Three Months Ended March 31, 2024", end=date(2024, 3, 31), q=1, fy=2024):
    return DetectedPeriod("quarterly", end, q, label, fy)


@pytest.fixture
def db(monkeypatch):
    from gotham.infrastructure.storage.mongo import earnings_values as normalize

    client = mongomock.MongoClient()
    monkeypatch.setattr(normalize, "_client", client)
    return client[normalize._NORMALIZE_DB]


@pytest.mark.parametrize(
    "label,end,expected",
    [
        ("Three Months Ended March 31, 2024", date(2024, 3, 31), date(2024, 1, 1)),
        ("Six Months Ended June 30, 2024", date(2024, 6, 30), date(2024, 1, 1)),
        ("three months ended February 29, 2024", date(2024, 2, 29), date(2023, 12, 1)),
        ("Thirteen Weeks Ended May 2, 2026", date(2026, 5, 2), date(2026, 2, 1)),
        ("13 weeks ended May 2, 2026", date(2026, 5, 2), date(2026, 2, 1)),
        ("Quarter ended March 31, 2024", date(2024, 3, 31), None),
    ],
)
def test_parse_period_start_date(label, end, expected):
    from gotham.infrastructure.storage.mongo.earnings_values import (
        parse_period_start_date,
    )

    assert parse_period_start_date(_q(label, end)) == expected


def test_annual_period_has_no_start_date():
    from gotham.infrastructure.storage.mongo.earnings_values import (
        parse_period_start_date,
    )

    assert (
        parse_period_start_date(
            DetectedPeriod("annual", date(2024, 12, 31), None, "Year", 2024)
        )
        is None
    )


def test_fiscal_and_official_period_exists(db):
    from gotham.infrastructure.storage.mongo.earnings_values import (
        fiscal_period_exists,
        official_filing_period_exists,
    )

    period = _q()
    assert not fiscal_period_exists(CIK, period)
    base = {
        "cik": CIK,
        "statement_type": "income",
        "reporting_period": {"fiscal_year": 2024, "quarter": 1},
    }
    db.concept_values_quarterly.insert_one({**base, "earning_data": True})
    assert fiscal_period_exists(CIK, period)
    assert not official_filing_period_exists(CIK, period)  # only 8-K data so far
    db.concept_values_quarterly.insert_one({**base, "form_type": "10-Q"})
    assert official_filing_period_exists(CIK, period)
    assert not fiscal_period_exists(CIK, _q(q=2))


def test_official_period_check_swallows_db_errors(monkeypatch):
    from gotham.infrastructure.storage.mongo import earnings_values as normalize

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(normalize, "_get_client", boom)
    assert normalize.official_filing_period_exists(CIK, _q()) is False


def test_recently_valued_concepts_use_last_n_periods(db):
    from gotham.infrastructure.storage.mongo.earnings_values import (
        get_recently_valued_concept_ids,
    )

    ids = [ObjectId() for _ in range(4)]
    for i, end in enumerate(["2023-06-30", "2023-09-30", "2023-12-31", "2024-03-31"]):
        db.concept_values_quarterly.insert_one(
            {
                "cik": CIK,
                "statement_type": "income",
                "concept_id": ids[i],
                "reporting_period": {"end_date": end},
            }
        )
    db.concept_values_quarterly.insert_one(
        {
            "cik": CIK,
            "statement_type": "balancesheet",
            "concept_id": ObjectId(),
            "reporting_period": {"end_date": "2024-03-31"},
        }
    )
    got = get_recently_valued_concept_ids(CIK, _q(), n_periods=3)
    assert got == {str(i) for i in ids[1:]}
    both = get_recently_valued_concept_ids(
        CIK, _q(), n_periods=1, statement_types=["income", "balancesheet"]
    )
    assert len(both) == 2
    assert get_recently_valued_concept_ids("other", _q()) == set()


def test_normalize_form_type():
    from gotham.infrastructure.storage.mongo.earnings_values import normalize_form_type

    from tests.support.golden import assert_golden_json

    cases = [
        "8-K",
        " 6-k ",
        "8-K/A",
        "6-K/A",
        "10-Q",
        "10-Q/A",
        "10-K",
        "20-F",
        "None",
        "",
    ]
    assert_golden_json(
        "integration/normalize_form_type.json",
        {repr(f): normalize_form_type(None if f == "None" else f) for f in cases},
    )


def test_upsert_earnings_document(monkeypatch):
    from gotham.infrastructure.storage.mongo import earnings_docs as mongo

    col = mongomock.MongoClient()["db"]["earnings"]
    monkeypatch.setattr(mongo, "get_collection", lambda: col)
    with pytest.raises(ValueError):
        mongo.upsert_earnings({"ticker": "X"})
    mongo.upsert_earnings({"_id": "ACME_2024_Q1", "eps": 1.0})
    mongo.upsert_earnings({"_id": "ACME_2024_Q1", "eps": 1.1})
    docs = list(col.find())
    assert len(docs) == 1 and docs[0]["eps"] == 1.1 and "scraped_at" in docs[0]
