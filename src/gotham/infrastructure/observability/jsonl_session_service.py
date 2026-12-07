"""The run ledger as an ADK session service (C8c, D-135).

``JsonlSessionService`` is a :class:`google.adk.sessions.BaseSessionService`
over the run ledger file (``session.jsonl``, see ``session_ledger.py``):

* one ADK session per run: the session id is the ledger's ``run_id``;
* one ADK event per ledger line: the line is the event's
  ``actions.state_delta[LEDGER_STATE_KEY]``, so ``session.state`` holds the
  latest record;
* ``append_event`` writes the record as one line, in the format the ledger
  has always used (``run_id`` and ``ts`` are filled in when missing).

The ledger is append-only: ``delete_session`` refuses. The synchronous
``write_record`` / ``read_records`` are what ``RunSession`` uses, so the
filings pipeline's resume and audit behavior does not change; an ADK
``Runner`` can be given the same store through this interface.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from google.adk.events import Event, EventActions
from google.adk.sessions import BaseSessionService, Session
from google.adk.sessions.base_session_service import (
    GetSessionConfig,
    ListSessionsResponse,
)

from gotham.infrastructure.observability.jsonl import append_line

#: ADK app name and user id of the filings run ledger.
LEDGER_APP_NAME = "gotham.filings"
LEDGER_USER_ID = "ledger"
#: ``state_delta`` key that carries one ledger record.
LEDGER_STATE_KEY = "ledger_record"


def _timestamp(record: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(record.get("ts"))).timestamp()
    except (TypeError, ValueError):
        return 0.0


class JsonlSessionService(BaseSessionService):
    """ADK session service whose store is the append-only run ledger file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ── the ledger file (synchronous; used by RunSession) ───────────────────
    def write_record(self, record: dict[str, Any]) -> None:
        """Append one record as one line (raises ``OSError`` on failure)."""
        append_line(self.path, json.dumps(record, default=str, ensure_ascii=False))

    def read_records(self) -> list[dict[str, Any]]:
        """Every complete, parseable record, in file order."""
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    # ── BaseSessionService ──────────────────────────────────────────────────
    def _event(self, record: dict[str, Any]) -> Event:
        return Event(
            author=LEDGER_USER_ID,
            invocation_id=str(record.get("run_id") or ""),
            actions=EventActions(state_delta={LEDGER_STATE_KEY: record}),
            timestamp=_timestamp(record),
        )

    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
    ) -> Session:
        # A run exists in the file once it writes its first record.
        return Session(
            id=(session_id or "").strip() or uuid.uuid4().hex,
            app_name=app_name,
            user_id=user_id,
            state=dict(state or {}),
            events=[],
            last_update_time=time.time(),
        )

    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: Optional[GetSessionConfig] = None,
    ) -> Optional[Session]:
        records = [r for r in self.read_records() if r.get("run_id") == session_id]
        if not records:
            return None
        events = [self._event(r) for r in records]
        if config is not None and config.after_timestamp is not None:
            events = [e for e in events if e.timestamp >= config.after_timestamp]
        if config is not None and config.num_recent_events is not None:
            events = (
                events[-config.num_recent_events :] if config.num_recent_events else []
            )
        return Session(
            id=session_id,
            app_name=app_name,
            user_id=user_id,
            state={LEDGER_STATE_KEY: records[-1]},
            events=events,
            last_update_time=_timestamp(records[-1]),
        )

    async def list_sessions(
        self, *, app_name: str, user_id: Optional[str] = None
    ) -> ListSessionsResponse:
        last: dict[str, float] = {}
        for rec in self.read_records():
            run_id = rec.get("run_id")
            if run_id:
                last[str(run_id)] = _timestamp(rec)
        return ListSessionsResponse(
            sessions=[
                Session(
                    id=run_id,
                    app_name=app_name,
                    user_id=user_id or LEDGER_USER_ID,
                    state={},
                    events=[],
                    last_update_time=ts,
                )
                for run_id, ts in last.items()
            ]
        )

    async def delete_session(
        self, *, app_name: str, user_id: str, session_id: str
    ) -> None:
        raise NotImplementedError("the run ledger is append-only")

    async def append_event(self, session: Session, event: Event) -> Event:
        event = await super().append_event(session, event)
        delta = event.actions.state_delta if event.actions else None
        record = (delta or {}).get(LEDGER_STATE_KEY)
        if isinstance(record, dict):
            self.write_record(
                {
                    "ts": datetime.now(tz=timezone.utc).isoformat(),
                    **record,
                    "run_id": session.id,
                }
            )
        return event
