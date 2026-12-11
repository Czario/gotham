"""Usage records priced from LLM_PRICES for the per-job cost limit (usage is not stored, D-209)."""

from __future__ import annotations

import pytest

from gotham.harness.tracing.usage import UsageRecord
from gotham.infrastructure.config.settings import parse_llm_prices
from gotham.infrastructure.observability.usage_store import price_record


def _rec(**kw):
    base = dict(
        run_id="r",
        agent="finalize_review",
        ticker="AAPL",
        step=1,
        model="deepseek-chat",
        input_tokens=1_000_000,
        output_tokens=500_000,
        cached_tokens=400_000,
        latency_ms=12.5,
        ok=True,
    )
    base.update(kw)
    return UsageRecord(**base)


def test_parse_llm_prices():
    assert parse_llm_prices("") == {}
    assert parse_llm_prices("deepseek-chat=0.27:1.10:0.07, llama-3.3=0.59:0.79") == {
        "deepseek-chat": (0.27, 1.10, 0.07),
        "llama-3.3": (0.59, 0.79, 0.59),
    }
    with pytest.raises(ValueError, match="LLM_PRICES"):
        parse_llm_prices("deepseek-chat=cheap")


def test_price_record_per_million_tokens_with_cached_input():
    prices = {"deepseek-chat": (0.27, 1.10, 0.07)}
    rec = price_record(_rec(), prices)
    # 600k uncached * 0.27 + 400k cached * 0.07 + 500k out * 1.10 (per 1M)
    assert rec.cost_usd == pytest.approx(0.162 + 0.028 + 0.55)


@pytest.mark.parametrize(
    "rec",
    [_rec(model="unknown"), _rec(input_tokens=None), _rec(ok=False, input_tokens=None)],
)
def test_no_price_without_a_known_model_and_counts(rec):
    assert price_record(rec, {"deepseek-chat": (1.0, 1.0, 1.0)}).cost_usd is None
