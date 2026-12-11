"""Model call pricing for the per-job cost limit (HAR-6).

Usage records are not stored: ``llm_usage``, ``agent_transcripts`` and
``agent_failures`` were removed (D-209).
"""

from __future__ import annotations

import dataclasses
from typing import Mapping

from gotham.harness.tracing.usage import UsageRecord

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


__all__ = ["Prices", "price_record"]
