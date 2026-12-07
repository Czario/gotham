"""SEC-2 (D-72): every document transport applies the URL policy.

``requests`` (``http_fetch``): each redirect hop checked, body capped.
curl: https only, ``--`` before the URL, pinned with ``--resolve``,
redirects followed here and checked. Playwright: a route guard on every
request. No network: the policy's resolver and the transports are faked.
"""

from __future__ import annotations

import os
import socket
import subprocess
from types import SimpleNamespace

import pytest

from gotham.infrastructure.documents import browser_fetch, http_fetch, url_policy

HOSTS = {
    "ir.acme.com": ["93.184.216.34"],
    "cdn.acme.com": ["93.184.216.35"],
    "www.sec.gov": ["23.33.96.92"],
    "evil.internal": ["10.0.0.7"],
}


def _resolve(host, port, *a, **k):
    if host not in HOSTS:
        raise socket.gaierror("nope")
    return [(socket.AF_INET, 1, 6, "", (ip, port)) for ip in HOSTS[host]]


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    from gotham.infrastructure.config import earnings as cfg

    monkeypatch.setattr(cfg, "DOCUMENT_FETCH_MAX_BYTES", 1000)
    monkeypatch.setattr(
        url_policy, "default_policy", lambda: url_policy.UrlPolicy(resolver=_resolve)
    )
    for mod in (http_fetch, browser_fetch):
        monkeypatch.setattr(
            mod, "default_policy", lambda: url_policy.UrlPolicy(resolver=_resolve)
        )


def FakeResp(status=200, body=b"", headers=None):
    """A real ``requests.Response`` over an in-memory body."""
    import io

    import requests
    from requests.structures import CaseInsensitiveDict

    r = requests.Response()
    r.status_code = status
    r.headers = CaseInsensitiveDict(headers or {})
    r.raw = io.BytesIO(body)
    r.encoding = "utf-8"
    return r


def _script(monkeypatch, responses):
    calls = []

    def request(method, url, **kw):
        calls.append((method, url, kw["allow_redirects"], kw["stream"]))
        return responses.pop(0)

    monkeypatch.setattr(http_fetch.requests, "request", request)
    return calls


def test_requests_follows_checked_redirects(monkeypatch):
    calls = _script(
        monkeypatch,
        [
            FakeResp(302, headers={"Location": "/pdf/q1.pdf"}),
            FakeResp(301, headers={"Location": "https://cdn.acme.com/q1.pdf"}),
            FakeResp(200, b"%PDF-1.7 body"),
        ],
    )
    r = http_fetch.get_binary("https://ir.acme.com/q1")
    assert r.content == b"%PDF-1.7 body"
    assert calls == [
        ("GET", "https://ir.acme.com/q1", False, True),
        ("GET", "https://ir.acme.com/pdf/q1.pdf", False, True),
        ("GET", "https://cdn.acme.com/q1.pdf", False, True),
    ]


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.internal/x",
        "http://cdn.acme.com/x",
        "https://169.254.169.254/latest",
        "file:///etc/passwd",
    ],
)
def test_requests_refuses_a_bad_redirect_hop(monkeypatch, location):
    calls = _script(monkeypatch, [FakeResp(302, headers={"Location": location})])
    with pytest.raises(url_policy.BlockedUrlError):
        http_fetch.get("https://ir.acme.com/q1")
    assert len(calls) == 1


def test_requests_refuses_before_connecting(monkeypatch):
    calls = _script(monkeypatch, [])
    with pytest.raises(url_policy.BlockedUrlError):
        http_fetch.get("https://evil.internal/")
    assert calls == []


def test_requests_redirect_limit(monkeypatch):
    _script(
        monkeypatch, [FakeResp(302, headers={"Location": "/again"}) for _ in range(6)]
    )
    with pytest.raises(url_policy.BlockedUrlError, match="redirects"):
        http_fetch.get("https://ir.acme.com/loop")


@pytest.mark.parametrize(
    "resp",
    [
        FakeResp(200, b"x" * 1001),
        FakeResp(200, b"x", headers={"Content-Length": "5000"}),
    ],
    ids=["streamed", "declared"],
)
def test_requests_size_cap(monkeypatch, resp):
    _script(monkeypatch, [resp])
    with pytest.raises(url_policy.BlockedUrlError, match="larger"):
        http_fetch.get("https://ir.acme.com/big")


def test_requests_head_and_sec_headers(monkeypatch):
    calls = []

    def request(method, url, **kw):
        calls.append((method, kw["headers"]["User-Agent"]))
        return FakeResp(200, b"<html>")

    monkeypatch.setattr(http_fetch.requests, "request", request)
    http_fetch.head("https://ir.acme.com/")
    assert http_fetch.get("https://www.sec.gov/x", sec=True).text == "<html>"
    assert calls[0][0] == "HEAD"
    assert calls[1][1] == os.environ["SEC_USER_AGENT"]  # KB-23 (D-115)


def _curl(monkeypatch, outcomes):
    commands = []

    def run(cmd, **kw):
        commands.append(cmd)
        rc, out, redirect = outcomes.pop(0)
        err = f"* trace\n[gotham] redirect_url={redirect}\n".encode()
        return subprocess.CompletedProcess(cmd, rc, out, err)

    monkeypatch.setattr(browser_fetch.subprocess, "run", run)
    return commands


def test_curl_command_is_pinned_and_https_only(monkeypatch):
    cmds = _curl(monkeypatch, [(0, b"%PDF", "")])
    assert (
        browser_fetch.fetch_binary_curl("https://ir.acme.com/q1.pdf", sec=False)
        == b"%PDF"
    )
    cmd = cmds[0]
    assert "--location" not in cmd
    assert cmd[cmd.index("--proto") + 1] == "=https"
    assert cmd[cmd.index("--resolve") + 1] == "ir.acme.com:443:93.184.216.34"
    assert cmd[cmd.index("--max-filesize") + 1] == "1000"
    assert cmd[-2:] == ["--", "https://ir.acme.com/q1.pdf"]
    assert "--user-agent" not in cmd


def test_curl_follows_checked_redirects(monkeypatch):
    cmds = _curl(
        monkeypatch, [(0, b"moved", "https://cdn.acme.com/q1.pdf"), (0, b"%PDF", "")]
    )
    assert (
        browser_fetch.fetch_binary_curl("https://www.sec.gov/q1.pdf", sec=True)
        == b"%PDF"
    )
    assert cmds[0][-1] == "https://www.sec.gov/q1.pdf" and "--user-agent" in cmds[0]
    assert cmds[1][-1] == "https://cdn.acme.com/q1.pdf"
    assert cmds[1][cmds[1].index("--resolve") + 1] == "cdn.acme.com:443:93.184.216.35"


@pytest.mark.parametrize(
    "outcomes",
    [
        [(0, b"moved", "https://evil.internal/x")],
        [(0, b"moved", "/again")] * 6,
        [(22, b"", "")],
        [(0, b"x" * 1001, "")],
    ],
    ids=["bad-hop", "relative-hop-refused", "curl-fail", "too-big"],
)
def test_curl_refusals_return_empty(monkeypatch, outcomes):
    _curl(monkeypatch, list(outcomes))
    assert browser_fetch.fetch_binary_curl("https://ir.acme.com/q1.pdf") == b""


def test_curl_never_runs_for_a_blocked_url(monkeypatch):
    cmds = _curl(monkeypatch, [])
    assert browser_fetch.fetch_binary_curl("-K/etc/passwd") == b""
    assert browser_fetch.fetch_binary_curl("https://evil.internal/") == b""
    assert cmds == []


def test_browser_fetchers_refuse_before_launching(monkeypatch):
    monkeypatch.setattr(
        browser_fetch, "sync_playwright", lambda: pytest.fail("launched")
    )
    import gotham.infrastructure.verification.sec_html_gate as gate

    monkeypatch.setattr(gate, "close_thread_playwright", lambda: None)
    assert browser_fetch.fetch_page_js("https://evil.internal/") == ""
    assert browser_fetch.fetch_binary("http://ir.acme.com/q1.pdf") == b""


@pytest.mark.parametrize(
    "exc",
    [browser_fetch.PlaywrightTimeout("slow"), RuntimeError("boom")],
    ids=["timeout", "error"],
)
def test_browser_fetchers_return_empty_when_playwright_fails(monkeypatch, exc):
    """A timeout or any other Playwright failure is logged and gives the
    empty result, for both the page and the binary fetcher."""

    def boom():
        raise exc

    monkeypatch.setattr(browser_fetch, "sync_playwright", boom)
    import gotham.infrastructure.verification.sec_html_gate as gate

    monkeypatch.setattr(gate, "close_thread_playwright", lambda: None)
    assert browser_fetch.fetch_page_js("https://ir.acme.com/q1") == ""
    assert browser_fetch.fetch_binary("https://ir.acme.com/q1.pdf") == b""


class FakeRoute:
    def __init__(self, url, rtype="document"):
        self.request = SimpleNamespace(url=url, resource_type=rtype)
        self.result = None

    def abort(self, reason=None):
        self.result = ("abort", reason)

    def continue_(self):
        self.result = ("continue", None)


def test_route_guard():
    guard = browser_fetch._route_guard(
        url_policy.UrlPolicy(resolver=_resolve), frozenset({"font"})
    )
    cases = {
        "https://ir.acme.com/page": ("continue", None),
        "https://ir.acme.com/other": ("continue", None),
        "https://evil.internal/admin": ("abort", "blockedbyclient"),
        "http://cdn.acme.com/x.js": ("abort", "blockedbyclient"),
        "https://169.254.169.254/latest/meta-data": ("abort", "blockedbyclient"),
    }
    for url, expected in cases.items():
        r = FakeRoute(url)
        guard(r)
        assert r.result == expected, url
    font = FakeRoute("https://ir.acme.com/f.woff", "font")
    guard(font)
    assert font.result == ("abort", None)
