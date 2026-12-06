"""One replayable transcript per agent loop run (OBS-2, D-81).

When an agent loop ends (result, no result, or error) the engine
(``harness/loop/agent.py``) emits a ``TranscriptRecord``: the run id, the
agent, a hash of its system prompt, the messages it exchanged with the model,
every tool call with its arguments and reply, the usage records of its model
calls, and how it ended. Sinks work as in ``usage``: plain callables, a
failing one is logged and skipped. Without a sink the record goes to the
``gotham.transcripts`` logger at DEBUG (as a short summary).
"""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)
_transcript_logger = logging.getLogger("gotham.transcripts")

#: Longest message content or tool reply kept in a transcript (characters);
#: longer ones are cut and the record is flagged ``truncated``.
MAX_CONTENT_CHARS = 200_000
TRUNCATED = "…[truncated]"

TranscriptSink = Callable[["TranscriptRecord"], None]
_SINKS: list[TranscriptSink] = []
_SINKS_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def prompt_hash(system_prompt: str) -> str:
    return hashlib.sha256(str(system_prompt).encode()).hexdigest()


@dataclass
class TranscriptRecord:
    run_id: Optional[str]
    agent: str
    ticker: Optional[str]
    prompt_hash: str
    model: Optional[str]
    messages: list[dict[str, Any]]
    tool_io: list[dict[str, Any]]
    usage: list[dict[str, Any]]
    outcome: str  # "finalized" | "no_result" | "error"
    steps: int
    result: Any = None
    error: Optional[str] = None
    truncated: bool = False
    started: datetime = field(default_factory=_now)
    ended: datetime = field(default_factory=_now)

    def to_doc(self) -> dict[str, Any]:
        return asdict(self)


class _Capper:
    """Cuts long texts and remembers whether it had to."""

    def __init__(self) -> None:
        self.truncated = False

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str) and len(value) > MAX_CONTENT_CHARS:
            self.truncated = True
            return value[:MAX_CONTENT_CHARS] + TRUNCATED
        if isinstance(value, list):
            return [self(v) for v in value]
        return value


def message_doc(message: Any, cap: Callable[[Any], Any]) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "type": getattr(message, "type", type(message).__name__),
        "content": cap(getattr(message, "content", "")),
    }
    for attr in ("tool_calls", "invalid_tool_calls"):
        calls = getattr(message, attr, None)
        if calls:
            doc[attr] = [
                {
                    "name": c.get("name"),
                    "args": c.get("args"),
                    "id": c.get("id"),
                    **({"error": c["error"]} if c.get("error") else {}),
                }
                for c in calls
            ]
    for attr in ("tool_call_id", "usage_metadata"):
        value = getattr(message, attr, None)
        if value:
            doc[attr] = value
    return doc


def build_record(
    *,
    run_id: Optional[str],
    agent: str,
    ticker: Optional[str],
    system_prompt: str,
    model: Optional[str],
    messages: list[Any],
    tool_io: list[dict[str, Any]],
    usage: list[dict[str, Any]],
    outcome: str,
    steps: int,
    result: Any = None,
    error: Optional[str] = None,
    started: Optional[datetime] = None,
) -> TranscriptRecord:
    cap = _Capper()
    docs = [message_doc(m, cap) for m in messages]
    io = [{**entry, "result": cap(entry.get("result"))} for entry in tool_io]
    return TranscriptRecord(
        run_id=run_id,
        agent=agent,
        ticker=ticker,
        prompt_hash=prompt_hash(system_prompt),
        model=model,
        messages=docs,
        tool_io=io,
        usage=usage,
        outcome=outcome,
        steps=steps,
        result=result,
        error=error,
        truncated=cap.truncated,
        started=started or _now(),
    )


def add_transcript_sink(sink: TranscriptSink) -> Callable[[], None]:
    """Register *sink*; returns a function that removes it again."""
    with _SINKS_LOCK:
        _SINKS.append(sink)

    def remove() -> None:
        with _SINKS_LOCK:
            if sink in _SINKS:
                _SINKS.remove(sink)

    return remove


def emit(record: TranscriptRecord) -> None:
    with _SINKS_LOCK:
        sinks = list(_SINKS)
    if not sinks:
        _transcript_logger.debug(
            "transcript run=%s agent=%s outcome=%s steps=%d messages=%d",
            record.run_id,
            record.agent,
            record.outcome,
            record.steps,
            len(record.messages),
        )
        return
    for sink in sinks:
        try:
            sink(record)
        except Exception as exc:  # noqa: BLE001 — transcripts never break a run
            logger.warning("transcript sink %r failed: %s", sink, exc)


__all__ = [
    "MAX_CONTENT_CHARS",
    "TRUNCATED",
    "TranscriptRecord",
    "TranscriptSink",
    "add_transcript_sink",
    "build_record",
    "emit",
    "message_doc",
    "prompt_hash",
]
