"""Characterization: what the workers publish on ``sec:worker:events`` (C13).

Recorded before the two ``WorkerProgressPublisher`` copies (XBRL worker,
earnings worker) became one (D-69). Reached through the worker modules'
names, which do not change. Timestamps are masked.
"""

from __future__ import annotations

import json

import pytest
import redis

from tests.support.golden import assert_golden_json


class FakeRedis:
    def __init__(self):
        self.published = []
        self.closed = False

    def publish(self, channel, data):
        event = json.loads(data)
        event["timestamp"] = "<ts>" if event.get("timestamp") else None
        self.published.append([channel, event])

    def close(self):
        self.closed = True


@pytest.fixture
def fake_redis(monkeypatch):
    made = []

    def from_url(url, **kw):
        made.append({"url": url, **kw})
        client = FakeRedis()
        made.append(client)
        return client

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(from_url))
    from gotham.infrastructure.config import earnings as cfg

    monkeypatch.setattr(cfg, "RUN_LOGS_ENABLED", False)
    return made


def _run(pub_cls, made, *, summary):
    pub = pub_cls("redis://fake:6379/0", "AAPL", "lr-1")
    pub.publish("fetch", "► fetching", kind="step_start")
    pub.publish("fetch", "[fetch]  Apple  (8-K)", 1234.5678)
    pub.publish("skip", "nothing new", kind="skip")
    if summary:
        pub.close(summary="✓ saved  (3 LLM calls)")
    else:
        pub.close()
    client = made[1]
    return {"connect": made[0], "events": client.published, "closed": client.closed}


def test_xbrl_worker_publisher(fake_redis):
    from gotham.interface.workers import xbrl_worker

    out = _run(xbrl_worker.WorkerProgressPublisher, fake_redis, summary=False)
    assert_golden_json("characterization/progress_events_xbrl.json", out)


@pytest.mark.parametrize("summary", [False, True])
def test_earnings_worker_publisher(fake_redis, summary):
    from gotham.interface.workers import earnings_worker

    out = _run(earnings_worker.WorkerProgressPublisher, fake_redis, summary=summary)
    assert_golden_json(
        f"characterization/progress_events_earnings_summary_{summary}.json", out
    )


def test_earnings_callbacks(fake_redis):
    from gotham.interface.workers import earnings_worker as w

    pub = w.WorkerProgressPublisher("redis://fake:6379/0", "AAPL", None)
    node_cb = w.make_node_callback(pub, "AAPL")
    count = [0]
    call_cb = w.make_call_callback(pub, "AAPL", count)
    node_cb("load_concepts_node", "start", "AAPL")
    node_cb("custom_thing_node", "start", "AAPL")
    node_cb(
        "fetch_document_node",
        "end",
        "AAPL",
        {"status": "fetched", "doc_type": "8-K"},
        55.0,
    )
    node_cb("fetch_document_node", "error", "AAPL", None, 1.0)
    for msg in [
        "  [llm]  chunk 1/1  → calling llm  (deepseek)",
        "[industry]  context injected",
        "[db]  query normalized_concepts",
        "LLM step → done",
        "   ",
    ]:
        call_cb(msg)
    pub.close()
    assert_golden_json(
        "characterization/progress_events_callbacks.json",
        {"events": fake_redis[1].published, "llm_calls": count[0]},
    )
