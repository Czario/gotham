"""C8c (D-135): the run ledger behind ADK's session-service interface."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from google.adk.events import Event, EventActions
from google.adk.sessions import BaseSessionService
from google.adk.sessions.base_session_service import GetSessionConfig

from gotham.infrastructure.observability.jsonl_session_service import (
    LEDGER_APP_NAME,
    LEDGER_STATE_KEY,
    LEDGER_USER_ID,
    JsonlSessionService,
)
from gotham.infrastructure.observability.session_ledger import RunSession

KW = {"app_name": LEDGER_APP_NAME, "user_id": LEDGER_USER_ID}


def run(coro):
    """Run *coro* on a fresh loop in its own thread, so a loop another test
    left running in this thread does not matter."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def test_run_session_records_are_adk_session_events(tmp_path):
    ledger = RunSession(tmp_path / "s.jsonl")
    assert isinstance(ledger.session_service, BaseSessionService)
    ledger.record_filing(cik="1", accession_number="A-1", status="saved")
    ledger.record_company(cik="1", ticker="ACME")

    svc = ledger.session_service
    session = run(svc.get_session(session_id=ledger.run_id, **KW))
    assert session is not None and session.id == ledger.run_id
    records = [e.actions.state_delta[LEDGER_STATE_KEY] for e in session.events]
    assert [r["event"] for r in records] == ["filing", "company"]
    assert session.state[LEDGER_STATE_KEY]["ticker"] == "ACME"
    assert run(svc.get_session(session_id="other", **KW)) is None

    last = run(
        svc.get_session(
            session_id=ledger.run_id,
            config=GetSessionConfig(num_recent_events=1),
            **KW,
        )
    )
    assert len(last.events) == 1


def test_adk_appended_events_are_ledger_lines_the_resume_index_reads(tmp_path):
    path = tmp_path / "s.jsonl"
    svc = JsonlSessionService(path)
    session = run(svc.create_session(session_id="run-1", **KW))
    record = {"event": "filing", "accession_number": "A-9", "status": "saved"}
    run(
        svc.append_event(
            session,
            Event(
                author="pipeline",
                actions=EventActions(state_delta={LEDGER_STATE_KEY: record}),
            ),
        )
    )
    # a non-ledger event writes nothing
    run(svc.append_event(session, Event(author="pipeline")))

    (line,) = path.read_text(encoding="utf-8").splitlines()
    stored = json.loads(line)
    assert stored["run_id"] == "run-1" and stored["status"] == "saved"
    assert "ts" in stored
    assert session.state[LEDGER_STATE_KEY]["accession_number"] == "A-9"
    assert RunSession(path).latest_status("A-9") == "saved"


def test_list_sessions_has_one_session_per_run_and_delete_refuses(tmp_path):
    path = tmp_path / "s.jsonl"
    a, b = RunSession(path), RunSession(path)
    a.record_company(cik="1")
    b.record_company(cik="2")
    a.record_company(cik="3")
    listed = run(a.session_service.list_sessions(app_name=LEDGER_APP_NAME))
    assert sorted(s.id for s in listed.sessions) == sorted([a.run_id, b.run_id])
    with pytest.raises(NotImplementedError, match="append-only"):
        run(a.session_service.delete_session(session_id=a.run_id, **KW))


def test_create_session_keeps_given_state_and_makes_an_id(tmp_path):
    svc = JsonlSessionService(tmp_path / "s.jsonl")
    session = run(svc.create_session(state={"k": 1}, **KW))
    assert session.id and session.state == {"k": 1}
    assert not (tmp_path / "s.jsonl").exists()
