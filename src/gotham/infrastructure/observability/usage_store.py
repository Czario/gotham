"""Usage records and agent transcripts stored in MongoDB (OBS-1 D-80, OBS-2 D-81).

``MongoUsageSink`` is registered by the interface layer with
``harness.tracing.usage.add_usage_sink``; it inserts one document per model
call into ``llm_usage``. Errors propagate to ``usage.emit``, which logs them
and carries on, so storage trouble never breaks an agent run.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Mapping

from gotham.harness.tracing.transcripts import TranscriptRecord
from gotham.harness.tracing.usage import UsageRecord

USAGE_COLLECTION = "llm_usage"
TRANSCRIPT_COLLECTION = "agent_transcripts"
FAILURE_COLLECTION = "agent_failures"

Prices = Mapping[str, tuple[float, float, float]]


def price_record(record: UsageRecord, prices: Prices) -> UsageRecord:
    """*record* with ``cost_usd`` set from *prices* (USD per million tokens),
    or left ``None`` when the model or the token counts are unknown."""
    price = prices.get(record.model or "")
    if price is None or record.input_tokens is None or record.output_tokens is None:
        return record
    inp, out, cached_in = price
    cached = min(record.cached_tokens or 0, record.input_tokens)
    cost = (
        (record.input_tokens - cached) * inp
        + cached * cached_in
        + record.output_tokens * out
    ) / 1_000_000
    return dataclasses.replace(record, cost_usd=round(cost, 8))


class MongoUsageSink:
    """Insert each usage record into ``db[llm_usage]``."""

    def __init__(self, db: Any, *, prices: Prices) -> None:
        self._collection = db[USAGE_COLLECTION]
        self._prices = dict(prices)

    def __call__(self, record: UsageRecord) -> None:
        self._collection.insert_one(price_record(record, self._prices).to_doc())


class MongoTranscriptSink:
    """Insert each agent transcript into ``db[agent_transcripts]``.

    Message and tool texts are already capped (``transcripts.MAX_CONTENT_CHARS``)
    so a document stays well under MongoDB's 16 MB limit for normal runs.
    """

    def __init__(self, db: Any) -> None:
        self._collection = db[TRANSCRIPT_COLLECTION]

    def __call__(self, record: TranscriptRecord) -> None:
        self._collection.insert_one(record.to_doc())


class MongoFailureSink:
    """Insert each degraded-failure record into ``db[agent_failures]`` (HAR-10)."""

    def __init__(self, db: Any) -> None:
        self._collection = db[FAILURE_COLLECTION]

    def __call__(self, record: Any) -> None:
        self._collection.insert_one(record.to_doc())


__all__ = [
    "FAILURE_COLLECTION",
    "MongoFailureSink",
    "TRANSCRIPT_COLLECTION",
    "USAGE_COLLECTION",
    "MongoTranscriptSink",
    "MongoUsageSink",
    "price_record",
]
