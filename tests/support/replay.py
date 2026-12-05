"""Record/replay ("cassette") wrapper for real LLM provider interactions.

A cassette is a JSON file holding a list of interactions.  Each interaction is
keyed by a stable hash of the request (message roles + contents + bound tool
names), so replays fail loudly if the prompt drifts.

Modes (environment variable ``GOTHAM_LLM_RECORD``):

* unset / ``0`` — **replay** (default).  Every request must match a recorded
  interaction; otherwise :class:`CassetteMiss` is raised.  No network, no keys.
* ``1`` — **record**.  Requests go to the wrapped real model and the responses
  are appended to the cassette.  Needs real API keys and network access, so run
  it only on purpose (``make record-evals``); tests that record must be marked
  ``live``.

The wrapper implements the same ``bind_tools`` / ``invoke`` contract as the
agent loops expect, so it can be installed with
:func:`tests.support.fake_llm.install_chat_llm`.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gotham.harness.models.messages import AIMessage, BaseMessage

CASSETTE_DIR = Path(__file__).resolve().parent.parent / "cassettes"


class CassetteMiss(AssertionError):
    """A replayed request was not found in the cassette."""


def recording_enabled() -> bool:
    return os.getenv("GOTHAM_LLM_RECORD", "0") == "1"


def _message_record(m: BaseMessage) -> dict[str, Any]:
    rec: dict[str, Any] = {"type": m.type, "content": m.content}
    if isinstance(m, AIMessage) and m.tool_calls:
        rec["tool_calls"] = [
            {"name": tc["name"], "args": tc["args"]} for tc in m.tool_calls
        ]
    return rec


def request_key(messages: list[BaseMessage], tool_names: list[str]) -> str:
    """Stable hash of a request.  Tool-call ids are excluded (they are random)."""
    payload = json.dumps(
        {
            "messages": [_message_record(m) for m in messages],
            "tools": sorted(tool_names),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _serialize_reply(msg: AIMessage) -> dict[str, Any]:
    return {
        "content": msg.content,
        "tool_calls": [
            {"name": tc["name"], "args": tc["args"], "id": tc.get("id") or ""}
            for tc in (msg.tool_calls or [])
        ],
        "usage_metadata": dict(getattr(msg, "usage_metadata", None) or {}),
    }


def _deserialize_reply(rec: dict[str, Any]) -> AIMessage:
    return AIMessage(
        content=rec.get("content", ""),
        tool_calls=[
            {
                "name": tc["name"],
                "args": tc["args"],
                "id": tc.get("id") or f"replay_{i}",
            }
            for i, tc in enumerate(rec.get("tool_calls", []))
        ],
    )


@dataclass
class Cassette:
    path: Path
    interactions: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, name: str) -> "Cassette":
        path = CASSETTE_DIR / f"{name}.json"
        data = json.loads(path.read_text()) if path.exists() else {"interactions": []}
        return cls(path=path, interactions=data["interactions"])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {"version": 1, "interactions": self.interactions},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    def find(self, key: str) -> dict[str, Any] | None:
        return next((i for i in self.interactions if i["key"] == key), None)


class ReplayChatModel:
    """Chat model that replays (or records) interactions from a cassette."""

    def __init__(self, cassette: str | Cassette, real_model: Any = None):
        self.cassette = (
            Cassette.load(cassette) if isinstance(cassette, str) else cassette
        )
        self.real_model = real_model
        self.tool_names: list[str] = []
        self._bound_real: Any = None
        self.keys_used: list[str] = []

    def bind_tools(self, tools, **kwargs):
        self.tool_names = [getattr(t, "name", str(t)) for t in tools]
        if recording_enabled():
            if self.real_model is None:
                raise RuntimeError("recording requires a real_model")
            self._bound_real = self.real_model.bind_tools(tools, **kwargs)
        return self

    def invoke(self, messages, *_, **__):
        key = request_key(list(messages), self.tool_names)
        self.keys_used.append(key)
        if recording_enabled():
            reply = self._bound_real.invoke(messages)
            self.cassette.interactions.append(
                {
                    "key": key,
                    "request": [_message_record(m) for m in messages],
                    "tools": sorted(self.tool_names),
                    "reply": _serialize_reply(reply),
                }
            )
            self.cassette.save()
            return reply
        hit = self.cassette.find(key)
        if hit is None:
            raise CassetteMiss(
                f"no recorded interaction for request {key} in {self.cassette.path.name}; "
                "the prompt or tools changed — re-record with GOTHAM_LLM_RECORD=1"
            )
        return _deserialize_reply(hit["reply"])
