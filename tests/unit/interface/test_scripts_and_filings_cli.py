"""Unit tests for interface scripts, filings CLI helpers, and RunLogSession."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import mongomock
import pytest

from gotham.infrastructure.observability.run_logger import (
    RunLogSession,
    build_run_log_path,
    next_serial_number,
    sanitize_ticker_tag,
)
from gotham.interface.cli import filings_cli
from gotham.interface.scripts import backfill_guidance_period_type


# ── backfill_guidance_period_type ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("period", "expected"),
    [
        ({"period_type": "annual"}, "annual"),
        ({"period_type": "multi_year"}, "annual"),
        ({"period_type": "quarterly"}, "quarterly"),
        ({"period_type": "ytd"}, "quarterly"),
        ({"period_type": "current_quarter"}, "quarterly"),
        ({"period_type": "other", "quarter": 2}, "quarterly"),
        ({"period_type": "other", "quarter": None}, "annual"),
        (None, "annual"),
    ],
)
def test_backfill_guidance_derive(period, expected: str) -> None:
    assert backfill_guidance_period_type.derive(period) == expected


def test_backfill_guidance_main_updates_missing_docs() -> None:
    client = mongomock.MongoClient()
    db = client[backfill_guidance_period_type._NORMALIZE_DB]
    col = db["guidance_values"]
    col.insert_many(
        [
            {"_id": "1", "period": {"period_type": "annual"}},
            {"_id": "2", "period": {"period_type": "quarterly"}},
            {"_id": "3", "period": {"period_type": "annual"}, "period_type": "annual"},
        ]
    )

    with patch.object(
        backfill_guidance_period_type, "_get_client", return_value=client
    ):
        rc = backfill_guidance_period_type.main()

    assert rc == 0
    assert col.find_one({"_id": "1"})["period_type"] == "annual"
    assert col.find_one({"_id": "2"})["period_type"] == "quarterly"
    assert col.find_one({"_id": "3"})["period_type"] == "annual"


# ── run_logger ────────────────────────────────────────────────────────────────


def test_run_logger_edge_cases(tmp_path: Path) -> None:
    assert sanitize_ticker_tag(None) == "RUN"
    assert sanitize_ticker_tag(["AAPL", "MSFT", "NVDA", "META"]) == "AAPL_AND_3MORE"

    (tmp_path / "subdir").mkdir()
    (tmp_path / "0003-AAPL-20260101T000000Z.log").write_text("x")
    assert next_serial_number(tmp_path) == "0004"

    fixed = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "0004-AAPL-20260101T000000Z.log").write_text("collision")
    serial, path = build_run_log_path("AAPL", log_dir=tmp_path, now_utc=fixed)
    assert serial == "0005"
    assert path.name == "0005-AAPL-20260101T000000Z.log"

    session = RunLogSession("AAPL", log_dir=tmp_path, debug=True, now_utc=fixed)
    root = logging.getLogger()
    old_level = root.level
    try:
        root.setLevel(logging.WARNING)
        p1 = session.attach()
        p2 = session.attach()  # idempotent second attach
        assert p1 == p2
        session.write_raw("summary line")
        assert "summary line\n" in p1.read_text()
    finally:
        session.close()
        root.setLevel(old_level)


# ── filings_cli helpers ───────────────────────────────────────────────────────


def test_filings_cli_fixture_and_batch_loading(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cik"):
        filings_cli.build_state_from_fixture({})

    payload = {
        "cik": "0000320193",
        "ticker": "AAPL",
        "company_name": "Apple Inc.",
        "form_type": "10-K",
        "accession_number": "0000320193-24-000123",
        "html_text": "<html>ok</html>",
        "statement_docs": [
            {"statement_type": "income", "data": []},
            {"statement_type": "balancesheet", "data": []},
            {"statement_type": "cash_flow", "data": []},
        ],
    }
    fx = tmp_path / "fixture.json"
    fx.write_text(json.dumps(payload))
    state = filings_cli.load_fixture_state(fx)
    assert state["cik"] == "0000320193"
    assert state["html_text"] == "<html>ok</html>"

    bad = tmp_path / "bad.json"
    bad.write_text('"not-a-dict"')
    with pytest.raises(ValueError, match="JSON object"):
        filings_cli.load_fixture_state(bad)

    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps({"filings": [payload]}))
    states = filings_cli.load_batch_states(batch_file)
    assert len(states) == 1

    acc = filings_cli._accumulate_quarterly(states)
    assert len(acc["0000320193"]) == 2  # income + cash_flow only

    bad_batch = tmp_path / "bad_batch.json"
    bad_batch.write_text('"nope"')
    with pytest.raises(ValueError, match="JSON list"):
        filings_cli.load_batch_states(bad_batch)


def test_filings_cli_run_once_paths(tmp_path: Path) -> None:
    fx = tmp_path / "fx.json"
    fx.write_text(
        json.dumps(
            {
                "cik": "0000320193",
                "ticker": "AAPL",
                "form_type": "10-K",
                "html_text": "<html></html>",
                "statement_docs": [],
            }
        )
    )

    fake_graph = MagicMock()
    fake_graph.invoke.return_value = {"status": "guidance_done"}
    with patch(
        "gotham.application.filings.pipeline.build_guidance_only_graph",
        return_value=fake_graph,
    ):
        out = filings_cli.run_once(str(fx), persist=False, guidance_only=True)
    assert out["status"] == "guidance_done"

    fake_persist_graph = MagicMock()
    fake_persist_graph.invoke.return_value = {"status": "saved"}
    with patch(
        "gotham.application.filings.pipeline.build_filing_graph",
        return_value=fake_persist_graph,
    ):
        out = filings_cli.run_once(
            str(fx),
            persist=True,
            norm_service=MagicMock(),
            report_store=MagicMock(),
        )
    assert out["status"] == "saved"

    with (
        patch(
            "gotham.application.filings.steps.normalize.make_normalize_node",
            return_value=lambda s: {**s, "status": "normalized"},
        ),
        patch(
            "gotham.application.filings.steps.validate.make_validate_node",
            return_value=lambda s: {**s, "status": "validated"},
        ),
    ):
        out = filings_cli.run_once(
            str(fx),
            persist=False,
            norm_service=MagicMock(),
        )
    assert out["status"] == "validated"
