"""E2E smoke: an earnings queue message through the 8-K worker.

Message → company lookup (Mongo) → initial state → graph → outcome → progress
events (Redis pub/sub).  Mongo is mongomock, Redis is fakeredis, and the graph
is a recorder (the graph internals are covered by harness/integration tests).
"""

from __future__ import annotations

import os
from pathlib import Path

import mongomock
import pytest

CIK = "0000000001"


@pytest.fixture
def worker_env(monkeypatch, fake_redis):
    from gotham.infrastructure.storage.redis import progress
    from gotham.interface.workers import earnings_worker as worker
    from gotham.infrastructure.storage.mongo import client as mongo_client
    from gotham.infrastructure.storage.mongo import earnings_values as normalize

    client = mongomock.MongoClient()
    client["normalize_data"]["companies"].insert_one(
        {
            "ticker_symbol": "ACME",
            "cik": CIK,
            "name": "Acme Corp",
            "corporate_info": {"fiscal_year_end": "1231"},
        }
    )
    monkeypatch.setattr(normalize, "_client", client)
    monkeypatch.setattr(worker, "create_mongo_client", lambda *a, **k: client)
    monkeypatch.setattr(worker, "get_database", lambda: client["normalize_data"])
    monkeypatch.setattr(mongo_client, "get_database", lambda: client["normalize_data"])
    monkeypatch.setattr(
        progress.Redis, "from_url", staticmethod(lambda *a, **k: fake_redis)
    )
    pubsub = fake_redis.pubsub()
    pubsub.subscribe("sec:worker:events")
    pubsub.get_message(timeout=0.1)

    def events():
        out = []
        while (m := pubsub.get_message(timeout=0.05)) is not None:
            if m["type"] == "message":
                out.append(m["data"])
        return out

    return worker, client, events


class RecorderGraph:
    def __init__(self, final):
        self.final = final
        self.states = []

    def invoke(self, state):
        self.states.append(dict(state))
        return {**state, **self.final}


def _uploaded_pdf(name="0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0.pdf") -> str:
    path = Path(os.environ["IR_TEMP_FILINGS_DIR"]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 fake")
    return name


SAVED = {
    "status": "saved",
    "concept_metrics": {"c1": 1.0, "c2": 2.0},
    "detected_period": {
        "period_type": "quarterly",
        "period_end": "2024-03-31",
        "quarter": 1,
        "period_label": "Three Months Ended March 31, 2024",
        "fiscal_year": 2024,
    },
}


def test_uploaded_filing_runs_graph_and_reports_saved(worker_env):
    worker, client, events = worker_env
    graph = RecorderGraph(SAVED)
    payload = {
        "ticker": "acme",
        "filing_type": "8-K",
        "temporary_filing_id": _uploaded_pdf(),
        "statements": "income, in",
    }
    assert worker._process_payload(graph, payload) is True
    state = graph.states[0]
    assert (state["ticker"], state["company_name"]) == ("ACME", "Acme Corp")
    assert "cik" not in state  # current behavior: CIK is resolved but not put in state
    assert state["local_filing_path"].endswith(
        "/0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0.pdf"
    )
    assert state["target_statements"] == ["income", "income"]
    assert state["replace"] is False and state["reload"] is False
    assert payload["_sec_period_label"]
    published = "\n".join(events())
    assert "uploaded investor-relations PDF" in published
    assert "Saved ACME" in published
    assert client["normalize_data"]["gotham_run_reports"].count_documents({}) == 1


def test_unknown_ticker_is_skipped_without_running_graph(worker_env):
    worker, _, events = worker_env
    graph = RecorderGraph(SAVED)
    assert (
        worker._process_payload(graph, {"ticker": "NOPE", "filing_type": "8-K"}) is True
    )
    assert graph.states == []
    assert "no company data is stored for NOPE" in "\n".join(events())


def test_failed_pipeline_returns_false_and_records_error(worker_env):
    worker, _, _ = worker_env
    graph = RecorderGraph(
        {"status": "failed", "error": "period agent produced no result"}
    )
    payload = {
        "ticker": "ACME",
        "filing_type": "8-K",
        "temporary_filing_id": _uploaded_pdf(
            "1b2b3b4b-0000-4000-8000-00000000000b.pdf"
        ),
        "mode": "replace",
    }
    assert worker._process_payload(graph, payload) is False
    assert payload["last_error"] == "period agent produced no result"
    assert graph.states[0]["replace"] is True and graph.states[0]["reload"] is True


def test_graph_exception_propagates(worker_env):
    worker, _, events = worker_env

    class Boom:
        def invoke(self, state):
            raise RuntimeError("provider down")

    with pytest.raises(RuntimeError):
        worker._process_payload(
            Boom(),
            {
                "ticker": "ACME",
                "filing_type": "8-K",
                "temporary_filing_id": _uploaded_pdf(
                    "1c2c3c4c-0000-4000-8000-00000000000c.pdf"
                ),
            },
        )
    assert "provider down" in "\n".join(events())


def _console(client) -> tuple[dict, str]:
    """The one recorded run and its lines, as the admin's Gotham console reads them."""
    db = client["normalize_data"]
    (run,) = db["gotham_cli_runs"].find({})
    batches = db["gotham_cli_run_output"].find({"run_id": run["run_id"]}).sort("seq", 1)
    return run, "\n".join(line for b in batches for line in b["lines"])


def _console_payload(name: str) -> dict:
    return {
        "ticker": "acme",
        "filing_type": "8-K",
        "temporary_filing_id": _uploaded_pdf(name),
        "mode": "upsert",
    }


def test_job_is_recorded_for_the_gotham_console(worker_env):
    worker, client, _ = worker_env
    payload = _console_payload("2b2b3b4b-0000-4000-8000-00000000000a.pdf")
    assert worker._process_payload(RecorderGraph(SAVED), payload) is True
    run, text = _console(client)
    assert (run["status"], run["exit_code"]) == ("completed", 0)
    assert (run["tickers"], run["mode"]) == (["ACME"], "upsert")
    assert run["command"] == "worker ACME 8-K"
    assert "Loading the 8-K filing for Acme Corp" in text
    assert text.count("Saved ACME") == 1


def test_failed_job_shows_its_reason_in_the_gotham_console(worker_env):
    worker, client, _ = worker_env
    graph = RecorderGraph({"status": "failed", "error": "Connection refused"})
    payload = _console_payload("2b2b3b4b-0000-4000-8000-00000000000b.pdf")
    assert worker._process_payload(graph, payload) is False
    run, text = _console(client)
    assert (run["status"], run["exit_code"]) == ("failed", 1)
    assert "Connection refused" in text


@pytest.mark.parametrize(
    ("error", "status"),
    [(RuntimeError("boom"), "failed"), (SystemExit(0), "interrupted")],
)
def test_raising_job_does_not_stay_running_in_the_console(worker_env, error, status):
    worker, client, _ = worker_env

    class Raises:
        def invoke(self, state):
            raise error

    payload = _console_payload("2b2b3b4b-0000-4000-8000-00000000000c.pdf")
    with pytest.raises(type(error)):
        worker._process_payload(Raises(), payload)
    assert _console(client)[0]["status"] == status


def test_error_before_the_graph_is_recorded(worker_env, monkeypatch):
    worker, client, _ = worker_env

    def no_state(*a, **k):
        raise RuntimeError("EDGAR lookup broke")

    monkeypatch.setattr("gotham.interface.cli.earnings._build_initial_state", no_state)
    payload = _console_payload("2b2b3b4b-0000-4000-8000-00000000000d.pdf")
    with pytest.raises(RuntimeError):
        worker._process_payload(RecorderGraph(SAVED), payload)
    run, text = _console(client)
    assert run["status"] == "failed"
    assert "EDGAR lookup broke" in text


def test_transient_events_are_not_console_lines(worker_env):
    from gotham.interface.workers.earnings_progress import (
        EarningsProgressPublisher,
        start_console_recording,
    )

    _, client, _ = worker_env
    pub = EarningsProgressPublisher("redis://fake:6379/0", "ACME", None)
    recorder = start_console_recording(pub, "ACME", {"filing_type": "8-K"})
    assert recorder is not None
    pub.publish("heartbeat", "alive", kind="heartbeat")
    pub.publish("call", "chatter", kind="status")
    pub.publish("fetch", "a real line")
    pub.close()
    recorder.finish("completed", 0)
    assert _console(client)[1].splitlines() == ["$ worker ACME 8-K", "a real line"]
