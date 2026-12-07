"""The gate's warm-browser pool: close, exit cleanup and recycling.

These paths otherwise run only from ``atexit`` in test workers, so whether
coverage saw them depended on exit order (the floor briefly recorded 77.5%
from one such run, D-102). Pinned here directly, with fake browsers.
"""

from __future__ import annotations

import threading

import pytest

from gotham.infrastructure.verification import sec_html_gate as gate


class _Closable:
    def __init__(self, *, fail: bool = False, connected: object = True) -> None:
        self.fail = fail
        self.connected = connected
        self.closed = 0
        self.stopped = 0

    def close(self) -> None:
        self.closed += 1
        if self.fail:
            raise RuntimeError("close failed")

    def stop(self) -> None:
        self.stopped += 1
        if self.fail:
            raise RuntimeError("stop failed")

    def is_connected(self) -> bool:
        if isinstance(self.connected, Exception):
            raise self.connected
        return bool(self.connected)


@pytest.mark.parametrize("fail", [False, True])
def test_close_entry_closes_browser_and_playwright_even_when_they_raise(fail):
    browser, pw = _Closable(fail=fail), _Closable(fail=fail)
    entry = {"browser": browser, "pw": pw, "uses": 7}
    gate._close_browser_entry(entry)
    assert browser.closed == 1 and pw.stopped == 1
    assert entry == {"uses": 0}


def test_exit_cleanup_closes_every_thread_entry(monkeypatch):
    browsers = [_Closable(), _Closable(fail=True)]
    entries = [{"browser": b, "pw": None, "uses": 1} for b in browsers]
    monkeypatch.setattr(gate, "_ALL_TLS_ENTRIES", list(entries))
    gate._cleanup_all_warm_browsers()
    assert [b.closed for b in browsers] == [1, 1]
    assert gate._ALL_TLS_ENTRIES == []


def test_close_thread_playwright_closes_this_threads_entry(monkeypatch):
    tls = threading.local()
    browser = _Closable()
    tls.entry = {"browser": browser, "pw": None, "uses": 3}
    monkeypatch.setattr(gate, "_BROWSER_TLS", tls)
    gate.close_thread_playwright()
    assert browser.closed == 1 and tls.entry["uses"] == 0


class _Chromium:
    def __init__(self) -> None:
        self.launched: list[_Closable] = []

    def launch(self, *, headless: bool, chromium_sandbox: bool) -> _Closable:
        browser = _Closable()
        self.launched.append(browser)
        return browser


class _PW:
    def __init__(self) -> None:
        self.chromium = _Chromium()


@pytest.mark.parametrize(
    ("old", "uses"),
    [
        (_Closable(connected=False), 1),  # disconnected
        (_Closable(connected=RuntimeError("gone")), 1),  # check raises
        (_Closable(), gate._MAX_WARM_CONTEXTS),  # used up
        (_Closable(connected=False, fail=True), 1),  # close raises too
    ],
)
def test_a_stale_warm_browser_is_closed_and_replaced(monkeypatch, old, uses):
    tls = threading.local()
    tls.entry = {"browser": old, "pw": None, "uses": uses}
    monkeypatch.setattr(gate, "_BROWSER_TLS", tls)
    pw = _PW()
    monkeypatch.setattr(gate, "get_thread_playwright", lambda: pw)
    monkeypatch.setattr(gate.os, "geteuid", lambda: 1000)
    monkeypatch.delenv("REQUIRE_CHROMIUM_SANDBOX", raising=False)
    old.closed = 0
    browser = gate._get_warm_unscripted_browser()
    assert old.closed == 1
    assert browser is pw.chromium.launched[-1] and browser is not old
    assert tls.entry["browser"] is browser and tls.entry["uses"] == 1


def test_a_healthy_warm_browser_is_reused(monkeypatch):
    tls = threading.local()
    warm = _Closable()
    tls.entry = {"browser": warm, "pw": None, "uses": 2}
    monkeypatch.setattr(gate, "_BROWSER_TLS", tls)
    assert gate._get_warm_unscripted_browser() is warm
    assert tls.entry["uses"] == 3 and warm.closed == 0
