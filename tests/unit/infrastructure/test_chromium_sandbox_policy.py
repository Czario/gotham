"""SH-2 (D-78): unscripted HTML rendering never silently falls back to an
unsandboxed Chromium while ``REQUIRE_CHROMIUM_SANDBOX`` is on (the default)."""

from __future__ import annotations

import threading

import pytest
from playwright.sync_api import Error as PlaywrightError

from gotham.domain.errors import ConfigError
from gotham.infrastructure.verification import sec_html_gate as gate


class _Browser:
    def __init__(self, sandbox: bool) -> None:
        self.sandbox = sandbox

    def is_connected(self) -> bool:
        return True

    def close(self) -> None:
        pass


class _Chromium:
    def __init__(self, sandbox_works: bool) -> None:
        self.sandbox_works = sandbox_works
        self.launches: list[bool] = []

    def launch(self, *, headless: bool, chromium_sandbox: bool) -> _Browser:
        self.launches.append(chromium_sandbox)
        if chromium_sandbox and not self.sandbox_works:
            raise PlaywrightError("No usable sandbox!")
        return _Browser(chromium_sandbox)


class _PW:
    def __init__(self, sandbox_works: bool) -> None:
        self.chromium = _Chromium(sandbox_works)

    def stop(self) -> None:
        pass


@pytest.fixture
def env(monkeypatch):
    """Fresh thread-local browser entry, a fake Playwright, a chosen uid."""

    def setup(*, sandbox_works: bool, uid: int = 1000, required: str | None = None):
        monkeypatch.setattr(gate, "_BROWSER_TLS", threading.local())
        pw = _PW(sandbox_works)
        monkeypatch.setattr(gate, "get_thread_playwright", lambda: pw)
        monkeypatch.setattr(gate.os, "geteuid", lambda: uid)
        if required is None:
            monkeypatch.delenv("REQUIRE_CHROMIUM_SANDBOX", raising=False)
        else:
            monkeypatch.setenv("REQUIRE_CHROMIUM_SANDBOX", required)
        return pw

    return setup


def test_sandbox_is_used_when_it_works(env):
    pw = env(sandbox_works=True)
    browser = gate._get_warm_unscripted_browser()
    assert browser.sandbox is True and pw.chromium.launches == [True]


@pytest.mark.parametrize("uid", [1000, 0])
def test_required_by_default_no_unsandboxed_fallback(env, uid):
    pw = env(sandbox_works=False, uid=uid)
    with pytest.raises(gate.ChromiumSandboxRequiredError) as info:
        gate._get_warm_unscripted_browser()
    assert isinstance(info.value, ConfigError)
    assert "REQUIRE_CHROMIUM_SANDBOX" in str(info.value)
    assert False not in pw.chromium.launches  # never launched unsandboxed


@pytest.mark.parametrize("uid", [1000, 0])
def test_opt_out_keeps_the_old_fallback(env, uid):
    pw = env(sandbox_works=False, uid=uid, required="0")
    browser = gate._get_warm_unscripted_browser()
    assert browser.sandbox is False and pw.chromium.launches[-1] is False


def test_startup_probe_aborts_when_required_and_unavailable(env):
    env(sandbox_works=False)
    with pytest.raises(gate.ChromiumSandboxRequiredError):
        gate.log_chromium_sandbox_status("worker-test", keep_warm=False)


def test_startup_probe_only_warns_when_opted_out(env):
    env(sandbox_works=False, required="false")
    assert gate.log_chromium_sandbox_status("worker-test", keep_warm=False) is False


def test_startup_probe_reports_ready(env):
    env(sandbox_works=True)
    assert gate.log_chromium_sandbox_status("worker-test", keep_warm=False) is True


# ── SH-3 (D-79): the startup probe fails fast when Chromium cannot start ─────


class _BrokenChromium(_Chromium):
    def launch(self, *, headless: bool, chromium_sandbox: bool) -> _Browser:
        self.launches.append(chromium_sandbox)
        raise PlaywrightError("Executable doesn't exist at /ms-playwright/chromium")


@pytest.mark.parametrize("required", [None, "0"])
def test_startup_probe_aborts_when_chromium_cannot_start(env, monkeypatch, required):
    pw = env(sandbox_works=True, required=required)
    pw.chromium = _BrokenChromium(True)
    # Required (default): the sandboxed launch is the only one tried, so the
    # sandbox error stops startup; opted out: ChromiumUnavailableError does.
    expected = (
        gate.ChromiumSandboxRequiredError
        if required is None
        else gate.ChromiumUnavailableError
    )
    with pytest.raises(expected) as info:
        gate.log_chromium_sandbox_status("worker-test", keep_warm=False)
    assert isinstance(info.value, ConfigError)
    assert "Executable doesn't exist" in str(info.value)
