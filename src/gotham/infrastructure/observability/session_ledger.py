"""Durable filing-run session (P7).

A JSONL ledger of what a run did — one record per filing, plus per-company
summaries — tagged with a ``run_id`` so runs are attributable and resumable.

Two uses:

* **resume** — accessions whose latest record is ``saved`` are skipped on a
  later run (``is_saved``), and
* **auditability** — a durable, greppable record of every outcome.

The real scraper keeps its authoritative de-duplication in MongoDB (the
existing-filing check); the session ledger is what makes the *headless batch*
resumable and gives every run a durable summary.

CONC-3 (D-105): writes are process-safe (one locked ``O_APPEND`` write per
line, ``jsonl.append_line``); the resume index reads new complete lines on
every query, so saves by other processes count; a save counts for resume only
when it was made by the same pipeline version (``resume_version``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from gotham.infrastructure.config.settings import env_str
from gotham.infrastructure.observability.jsonl import append_line, read_complete_lines

logger = logging.getLogger(__name__)

DEFAULT_STATE_DIR = ".filings_agent"


def _digest_sources(roots: list[Path]) -> str:
    h = hashlib.sha256()
    for root in roots:
        for file in sorted(root.rglob("*.py")):
            h.update(str(file.relative_to(root)).encode("utf-8"))
            h.update(b"\0")
            h.update(file.read_bytes())
            h.update(b"\0")
    return h.hexdigest()[:16]


@lru_cache(maxsize=1)
def resume_version() -> str:
    """Digest of the filings pipeline source: its steps, agents, prompts and
    tools (``application/filings``) and its rules (``domain/filings``). A filing
    saved by another version is processed again on resume."""
    import gotham.application.filings as app_filings
    import gotham.domain.filings as domain_filings

    roots = [
        Path(m.__file__).parent
        for m in (app_filings, domain_filings)
        if m.__file__ is not None
    ]
    return _digest_sources(roots)


def default_session_path() -> str:
    return str(Path(env_str("AGENT_STATE_DIR") or DEFAULT_STATE_DIR) / "session.jsonl")


class RunSession:
    """Thread-safe JSONL ledger of filing/company outcomes."""

    def __init__(self, path: str | Path):
        self.run_id = uuid.uuid4().hex
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # accession -> (latest status, resume version of that record)
        self._index: dict[str, tuple[str, Optional[str]]] = {}
        self._offset = 0

    # ── writing ────────────────────────────────────────────────────────────
    def record(self, event: str, **fields: Any) -> dict:
        entry = {
            "ts": datetime.now(tz=timezone.utc).isoformat(),
            "run_id": self.run_id,
            "event": event,
            **fields,
        }
        line = json.dumps(entry, default=str, ensure_ascii=False)
        try:
            append_line(self.path, line)
        except OSError as exc:  # session logging is best-effort
            logger.warning("session write failed (%s): %s", self.path, exc)
        return entry

    def record_filing(
        self,
        *,
        cik: str,
        accession_number: Optional[str],
        status: str,
        **fields: Any,
    ) -> dict:
        fields.setdefault("resume_version", resume_version())
        return self.record(
            "filing",
            cik=str(cik) if cik is not None else None,
            accession_number=accession_number,
            status=status,
            **fields,
        )

    def record_company(self, *, cik: str, ticker: str = "", **fields: Any) -> dict:
        return self.record("company", cik=str(cik), ticker=ticker, **fields)

    # ── reading ────────────────────────────────────────────────────────────
    def records(self) -> list[dict]:
        if not self.path.is_file():
            return []
        out: list[dict] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def _ensure_index(self) -> dict[str, tuple[str, Optional[str]]]:
        """The index, brought up to date with lines added since the last call
        (by this process or any other)."""
        with self._lock:
            lines, offset = read_complete_lines(self.path, self._offset)
            if offset < self._offset:  # file replaced: rebuild
                self._index = {}
            self._offset = offset
            for line in lines:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                accession = rec.get("accession_number")
                status = rec.get("status")
                if accession and status:
                    self._index[str(accession)] = (
                        str(status),
                        rec.get("resume_version"),
                    )
            return self._index

    def _saved_now(self, entry: tuple[str, Optional[str]]) -> bool:
        status, version = entry
        return status == "saved" and version == resume_version()

    def saved_accessions(self) -> set[str]:
        """Accessions whose latest record is ``saved`` by this pipeline version."""
        return {a for a, e in self._ensure_index().items() if self._saved_now(e)}

    def is_saved(self, accession_number: Optional[str]) -> bool:
        if not accession_number:
            return False
        entry = self._ensure_index().get(str(accession_number))
        return entry is not None and self._saved_now(entry)

    def latest_status(self, accession_number: Optional[str]) -> Optional[str]:
        if not accession_number:
            return None
        entry = self._ensure_index().get(str(accession_number))
        return entry[0] if entry else None

    def summary(self) -> dict:
        """Counts by status plus the company records."""
        counts: dict[str, int] = {}
        companies: list[dict] = []
        for rec in self.records():
            if rec.get("event") == "company":
                companies.append(rec)
                continue
            if rec.get("event") != "filing":
                continue
            key = str(rec.get("status") or "unknown")
            counts[key] = counts.get(key, 0) + 1
        return {
            "run_id": self.run_id,
            "path": str(self.path),
            "filings": sum(counts.values()),
            "counts": counts,
            "companies": companies,
        }


def build_session(path: Optional[str] = None) -> RunSession:
    """Build the durable run session (P7).

    Always returns a session: ``AGENT_SESSION_FILE`` overrides the default
    ``.filings_agent/session.jsonl`` location so runs are resumable by default.
    """
    target = path or env_str("AGENT_SESSION_FILE") or default_session_path()
    return RunSession(target)


def build_run_session(path: Optional[str] = None) -> Optional[RunSession]:
    """Opt-in variant: ``None`` when no session path is configured."""
    target = path or env_str("AGENT_SESSION_FILE") or None
    if not target:
        return None
    try:
        return RunSession(target)
    except OSError as exc:
        logger.warning("could not create run session %s: %s", target, exc)
        return None
