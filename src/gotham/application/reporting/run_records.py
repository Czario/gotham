"""One run record per job, whatever its terminal state (OBS-3, D-82).

The workers build one with ``build_run_record`` when a job ends: completed,
failed and re-queued (``retrying``), moved to the dead-letter queue
(``dead_lettered``) or refused before running (``rejected``). The run id is
the one the job's usage records and agent transcripts carry (OBS-1/OBS-2).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Optional

OUTCOMES = ("completed", "retrying", "dead_lettered", "rejected")
FAILED_OUTCOMES = ("retrying", "dead_lettered", "rejected")


def build_run_record(
    payload: Mapping[str, Any],
    *,
    pipeline: str,
    outcome: str,
    run_id: Optional[str],
    started: Optional[datetime] = None,
    error: Optional[str] = None,
    ended: Optional[datetime] = None,
) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown run outcome {outcome!r}")
    ended = ended or datetime.now(timezone.utc)
    return {
        "run_id": run_id,
        "pipeline": pipeline,
        "outcome": outcome,
        "ticker": str(payload.get("ticker") or "").upper() or None,
        "cik": payload.get("cik"),
        "form_type": (
            str(payload.get("filing_type") or payload.get("form_type") or "").upper()
            or None
        ),
        "accession_number": payload.get("accession_number"),
        "load_request_id": (
            str(payload["load_request_id"]) if payload.get("load_request_id") else None
        ),
        "attempts": int(payload.get("attempts") or 0),
        "error": (error if error is not None else payload.get("last_error")) or None,
        "started": started,
        "ended": ended,
        "duration_s": (
            round((ended - started).total_seconds(), 3) if started else None
        ),
    }


__all__ = ["FAILED_OUTCOMES", "OUTCOMES", "build_run_record"]
