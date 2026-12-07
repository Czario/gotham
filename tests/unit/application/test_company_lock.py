"""CONC-1a (D-102): one company's write phases never overlap.

Filings persist, the earnings save and earnings Q4 run under one lock per
company (``company:<10-digit CIK>``), shared by both pipelines because they
write the same company data. A lock that cannot be had in time fails the step
with a retryable "company lock busy" error and writes nothing.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

import pytest

from gotham.application import company_lock as cl
from gotham.domain.errors import LockUnavailableError


@pytest.fixture(autouse=True)
def _restore():
    saved = cl.get_company_lock()
    yield
    cl.configure_company_lock(saved)


def test_key_is_the_padded_cik():
    assert cl.company_key("320193") == "company:0000320193"
    assert cl.company_key("0000320193") == "company:0000320193"
    assert cl.company_key(" 320193 ") == "company:0000320193"


def test_default_is_an_in_process_lock():
    assert isinstance(cl.get_company_lock(), cl.LocalCompanyLock)


def test_local_lock_serializes_one_key_and_not_others():
    lock = cl.LocalCompanyLock(wait_s=0.05)
    with lock.hold("company:1"):
        with pytest.raises(LockUnavailableError, match="company lock busy"):
            with lock.hold("company:1"):
                pass  # pragma: no cover
        with lock.hold("company:2"):
            pass
    with lock.hold("company:1"):  # released after the block
        pass


def test_local_lock_is_released_when_the_block_raises():
    lock = cl.LocalCompanyLock(wait_s=0.05)
    with pytest.raises(RuntimeError):
        with lock.hold("company:1"):
            raise RuntimeError("write failed")
    with lock.hold("company:1"):
        pass


def test_local_lock_waits_for_another_thread():
    lock = cl.LocalCompanyLock(wait_s=2.0)
    order: list[str] = []
    held = threading.Event()

    def first():
        with lock.hold("company:1"):
            held.set()
            order.append("first-in")
            threading.Event().wait(0.2)
            order.append("first-out")

    t = threading.Thread(target=first)
    t.start()
    held.wait(1)
    with lock.hold("company:1"):
        order.append("second-in")
    t.join()
    assert order == ["first-in", "first-out", "second-in"]


def test_lock_unavailable_is_retryable_text():
    from gotham.harness.orchestration.failure_rules import job_is_retryable

    exc = LockUnavailableError("company:0000320193")
    assert "company lock busy" in str(exc)
    assert exc.retryable is True
    assert job_is_retryable(str(exc))


# ── the three write steps ────────────────────────────────────────────────────


class RecordingLock:
    def __init__(self, busy: bool = False):
        self.busy = busy
        self.keys: list[str] = []
        self.inside = False

    @contextmanager
    def hold(self, key: str):
        self.keys.append(key)
        if self.busy:
            raise LockUnavailableError(key)
        self.inside = True
        try:
            yield
        finally:
            self.inside = False


def test_filings_persist_runs_under_the_company_lock(monkeypatch):
    from gotham.application.filings.steps import persist

    lock = RecordingLock()
    cl.configure_company_lock(lock)
    inside: list[bool] = []
    monkeypatch.setattr(
        persist,
        "_persist_unlocked",
        lambda norm_service, enforce, state: (
            inside.append(lock.inside) or {**state, "status": "saved"}
        ),
    )
    out = persist.make_persist_node(object())({"cik": "320193"})
    assert out["status"] == "saved" and inside == [True]
    assert lock.keys == ["company:0000320193"]


def test_filings_persist_fails_retryably_when_the_lock_is_busy(monkeypatch):
    from gotham.application.filings.steps import persist

    cl.configure_company_lock(RecordingLock(busy=True))
    called: list[int] = []
    monkeypatch.setattr(
        persist, "_persist_unlocked", lambda *a: called.append(1) or a[-1]
    )
    out = persist.make_persist_node(object())({"cik": "320193"})
    assert out["status"] == "failed" and "company lock busy" in out["error"]
    assert called == []


def test_filings_persist_without_a_cik_runs_unlocked(monkeypatch):
    from gotham.application.filings.steps import persist

    lock = RecordingLock()
    cl.configure_company_lock(lock)
    monkeypatch.setattr(
        persist, "_persist_unlocked", lambda n, e, state: {**state, "status": "x"}
    )
    assert persist.make_persist_node(object())({})["status"] == "x"
    assert lock.keys == []


@pytest.mark.parametrize(
    ("module", "node", "inner"),
    [
        (
            "gotham.application.earnings.steps.save",
            "mongodb_save_node",
            "_save_unlocked",
        ),
        (
            "gotham.application.earnings.steps.q4",
            "calculate_q4_node",
            "_q4_unlocked",
        ),
    ],
)
def test_earnings_write_steps_run_under_the_company_lock(
    module, node, inner, monkeypatch
):
    import importlib

    mod = importlib.import_module(module)
    lock = RecordingLock()
    cl.configure_company_lock(lock)
    inside: list[bool] = []
    monkeypatch.setattr(
        mod, inner, lambda state: inside.append(lock.inside) or {**state, "ok": 1}
    )
    out = getattr(mod, node)({"cik": "0000320193", "ticker": "AAPL"})
    assert out["ok"] == 1 and inside == [True]
    assert lock.keys == ["company:0000320193"]

    cl.configure_company_lock(RecordingLock(busy=True))
    called: list[int] = []
    monkeypatch.setattr(mod, inner, lambda state: called.append(1) or state)
    out = getattr(mod, node)({"cik": "0000320193", "ticker": "AAPL"})
    assert out["status"] == "failed" and "company lock busy" in out["error"]
    assert called == []


# ── workers install the Redis lease ──────────────────────────────────────────


def test_install_company_lock_uses_a_redis_lease():
    import fakeredis

    from gotham.infrastructure.storage.redis.locks import RedisCompanyLock
    from gotham.interface.composition import install_company_lock

    client = fakeredis.FakeRedis()
    install_company_lock(client)
    lock = cl.get_company_lock()
    assert isinstance(lock, RedisCompanyLock) and lock.client is client


def test_install_company_lock_defaults_to_the_configured_redis(monkeypatch):
    import fakeredis

    from gotham.infrastructure.storage.redis import client as redis_client
    from gotham.interface.composition import install_company_lock

    configured = fakeredis.FakeRedis()
    monkeypatch.setattr(redis_client, "get_redis_client", lambda: configured)
    install_company_lock()
    assert cl.get_company_lock().client is configured


@pytest.mark.parametrize(
    "path",
    [
        "src/gotham/interface/workers/earnings_worker.py",
        "src/gotham/interface/workers/xbrl_worker.py",
    ],
)
def test_both_workers_install_the_lease_at_startup(path):
    from pathlib import Path

    assert "install_company_lock()" in Path(path).read_text()
