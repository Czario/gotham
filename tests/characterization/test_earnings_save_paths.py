"""Pin the earnings save node's skip and failure paths (earnings_agents/nodes/save.py).

These branches had no test. One of them was hidden from coverage until the
one-time repo format split ``if not cik: reason_parts.append(...)`` over two
lines (decisions D-24). They pin CURRENT behavior, right or wrong.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from gotham.infrastructure.config import earnings as _config
from gotham.application.earnings.steps.save import mongodb_save_node

PERIOD = {
    "period_type": "quarterly",
    "period_end": "2026-06-30",
    "quarter": 2,
    "fiscal_year": 2026,
    "period_label": "Three Months Ended June 30, 2026",
}


def _state(**overrides):
    state = {
        "ticker": "TEST",
        "company_name": "Test Co",
        "status": "extracted",
        "findings": [],
        "currency_metadata": {"currency": "USD"},
        "cik": "000123",
        "concept_metrics": {"abc": 1.0},
        "detected_period": dict(PERIOD),
    }
    state.update(overrides)
    return state


@pytest.fixture(autouse=True)
def _strict():
    _config.STRICT_ACCURACY = True
    yield
    _config.STRICT_ACCURACY = True


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"cik": None}, "no CIK"),
        ({"concept_metrics": {}}, "no concept_metrics"),
        ({"cik": None, "concept_metrics": {}}, "no concept_metrics, no CIK"),
    ],
)
def test_missing_cik_or_metrics_skips_the_write_but_reports_saved(
    overrides, reason, caplog
):
    calls: list[str] = []
    with (
        patch(
            "gotham.infrastructure.storage.mongo.earnings_values.upsert_concept_values"
        ) as upsert,
        patch("gotham.harness.tracing.hooks.report_call", side_effect=calls.append),
        caplog.at_level(
            logging.WARNING, logger="gotham.application.earnings.steps.save"
        ),
    ):
        out = mongodb_save_node(_state(**overrides))
    upsert.assert_not_called()
    # current behavior: a skipped write still reports status "saved"
    assert out["status"] == "saved"
    assert calls[-1] == f"  [save]  skipped — {reason}"
    assert "Skipping normalize_data upsert for TEST" in caplog.text


def test_invalid_period_fails_the_save():
    out = mongodb_save_node(_state(detected_period={"period_type": "quarterly"}))
    assert out["status"] == "failed"
    assert out["error"].startswith(
        "Refusing to save TEST: invalid period-agent result:"
    )


def test_upsert_error_fails_the_save_with_the_message():
    with patch(
        "gotham.infrastructure.storage.mongo.earnings_values.upsert_concept_values",
        side_effect=RuntimeError("mongo down"),
    ):
        out = mongodb_save_node(_state())
    assert out["status"] == "failed"
    assert out["error"] == "normalize_data upsert failed: mongo down"


def test_pending_replace_does_not_change_the_upsert_call():
    """KB-4 context: `_pending_replace` only changes the progress message."""
    with patch(
        "gotham.infrastructure.storage.mongo.earnings_values.upsert_concept_values",
        return_value=1,
    ) as upsert:
        out = mongodb_save_node(_state(_pending_replace={"cik": "000123"}))
    assert out["status"] == "saved"
    assert upsert.call_args.kwargs["hard_replace"] is False


def test_a_saved_release_gives_its_rows_line_ids_and_metric_keys(monkeypatch):
    """D-251: the save looked for a ``db`` the value store never had and skipped this."""
    import mongomock

    from gotham.infrastructure.storage.mongo import earnings_values

    db = mongomock.MongoClient()["normalize_data"]
    row = {
        "cik": "000123",
        "statement_type": "income",
        "concept": "us-gaap:Revenues",
        "label": "Revenues",
        "path": "001",
    }
    row_id = db["normalized_concepts_quarterly"].insert_one(dict(row)).inserted_id
    db["concept_values_quarterly"].insert_one(
        {
            "cik": "000123",
            "statement_type": "income",
            "concept_id": row_id,
            "value": 5.0,
            "reporting_period": {
                "fiscal_year": 2026,
                "quarter": 2,
                "end_date": "2026-06-30",
            },
        }
    )
    monkeypatch.setattr(earnings_values, "normalize_database", lambda: db)
    monkeypatch.setattr(earnings_values, "upsert_concept_values", lambda **kw: 1)

    assert mongodb_save_node(_state())["status"] == "saved"

    line = db["company_lines"].find_one({"cik": "000123"})
    stored = db["normalized_concepts_quarterly"].find_one({"_id": row_id})
    assert stored["line_id"] == line["line_id"]
    assert "revenue" in line["metrics"]


def test_a_failed_line_id_update_does_not_fail_the_save(monkeypatch, caplog):
    from gotham.infrastructure.storage.mongo import earnings_values

    def broken():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(earnings_values, "normalize_database", broken)
    monkeypatch.setattr(earnings_values, "upsert_concept_values", lambda **kw: 1)
    assert mongodb_save_node(_state())["status"] == "saved"
    assert "line_id / metric_keys update skipped for 000123: mongo down" in caplog.text
