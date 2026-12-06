"""OBS-1 (D-80): usage records priced from LLM_PRICES and stored in Mongo."""

from __future__ import annotations

import pytest

from gotham.harness.tracing.usage import UsageRecord
from gotham.infrastructure.config.settings import parse_llm_prices
from gotham.infrastructure.observability.usage_store import (
    USAGE_COLLECTION,
    MongoUsageSink,
    price_record,
)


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


class _Coll:
    def __init__(self, fail=False):
        self.docs, self.fail = [], fail

    def insert_one(self, doc):
        if self.fail:
            raise RuntimeError("mongo down")
        self.docs.append(doc)


def test_mongo_sink_inserts_priced_docs():
    coll = _Coll()
    sink = MongoUsageSink(
        {USAGE_COLLECTION: coll}, prices={"deepseek-chat": (1.0, 2.0, 0.5)}
    )
    sink(_rec())
    (doc,) = coll.docs
    assert doc["run_id"] == "r" and doc["agent"] == "finalize_review"
    assert doc["cost_usd"] == pytest.approx(0.6 + 0.2 + 1.0)
    assert USAGE_COLLECTION == "llm_usage"


def test_mongo_sink_errors_propagate_to_emit_which_logs_them():
    sink = MongoUsageSink({USAGE_COLLECTION: _Coll(fail=True)}, prices={})
    with pytest.raises(RuntimeError, match="mongo down"):
        sink(_rec())


def test_install_run_records_registers_one_set_of_sinks(monkeypatch):
    from gotham.harness.tracing import transcripts, usage
    from gotham.interface import composition
    from gotham.infrastructure.observability.usage_store import TRANSCRIPT_COLLECTION

    monkeypatch.setenv("LLM_PRICES", "deepseek-chat=1:2")
    first = {
        USAGE_COLLECTION: _Coll(),
        TRANSCRIPT_COLLECTION: _Coll(),
        "pipeline_runs": _Coll(),
        "agent_failures": _Coll(),
    }
    second = {
        USAGE_COLLECTION: _Coll(),
        TRANSCRIPT_COLLECTION: _Coll(),
        "pipeline_runs": _Coll(),
        "agent_failures": _Coll(),
    }
    composition.install_run_records(first)
    composition.install_run_records(second)  # replaces
    try:
        usage.emit(_rec())
        transcripts.emit(
            transcripts.build_record(
                run_id="r",
                agent="a",
                ticker=None,
                system_prompt="S",
                model=None,
                messages=[],
                tool_io=[],
                usage=[],
                outcome="no_result",
                steps=0,
            )
        )
        from gotham.harness.tracing.failures import record_failure

        record_failure("hierarchy", RuntimeError("x"), degraded=True)
    finally:
        composition.remove_run_records()
    assert (
        first[USAGE_COLLECTION].docs == [] and first[TRANSCRIPT_COLLECTION].docs == []
    )
    assert second[USAGE_COLLECTION].docs[0]["cost_usd"] == pytest.approx(
        0.6 + 0.4 + 1.0
    )
    assert second[TRANSCRIPT_COLLECTION].docs[0]["outcome"] == "no_result"
    assert first["agent_failures"].docs == []
    assert second["agent_failures"].docs[0]["component"] == "hierarchy"


def test_llm_prices_reads_the_environment_and_rejects_bad_arity(monkeypatch):
    from gotham.infrastructure.config import settings

    monkeypatch.setenv("LLM_PRICES", "m=1:2")
    assert settings.llm_prices() == {"m": (1.0, 2.0, 1.0)}
    monkeypatch.delenv("LLM_PRICES")
    assert settings.llm_prices() == {}
    with pytest.raises(ValueError, match="LLM_PRICES"):
        parse_llm_prices("m=1:2:3:4")


def test_require_chromium_sandbox_switch(monkeypatch):
    from gotham.infrastructure.config import settings

    for raw, expected in [
        (None, True),
        ("", True),
        ("0", False),
        ("off", False),
        ("1", True),
    ]:
        if raw is None:
            monkeypatch.delenv("REQUIRE_CHROMIUM_SANDBOX", raising=False)
        else:
            monkeypatch.setenv("REQUIRE_CHROMIUM_SANDBOX", raw)
        assert settings.require_chromium_sandbox() is expected
    monkeypatch.setenv("SOME_STRICT_FLAG", "")
    assert settings.env_bool("SOME_STRICT_FLAG", default=True, strict=True) is True


def test_install_run_records_defaults_to_the_configured_database(monkeypatch):
    from gotham.interface import composition
    from gotham.infrastructure.storage.mongo import client

    coll = _Coll()
    monkeypatch.setattr(
        client,
        "get_database",
        lambda *a, **k: {
            USAGE_COLLECTION: coll,
            "agent_transcripts": _Coll(),
            "pipeline_runs": _Coll(),
            "agent_failures": _Coll(),
        },
    )
    usage_sink, _ = composition.install_run_records()
    try:
        usage_sink(_rec())
    finally:
        composition.remove_run_records()
    assert len(coll.docs) == 1
