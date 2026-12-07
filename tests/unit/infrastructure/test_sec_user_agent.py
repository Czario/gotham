"""KB-23 (D-115): every request to SEC sends ``SEC_USER_AGENT`` when it is set.

Before, the submissions client, the URL detector, both ticker resolvers, the
EDGAR client, the document fetchers (requests and curl), the XBRL directory
lookup and the gate's asset fetch each sent a hard-coded User-Agent. SEC
identifies (and throttles) callers by User-Agent, so an operator could not
put their own contact on the pipeline's traffic. When the variable is unset
or blank each caller keeps its previous default.
"""

from __future__ import annotations

from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT

import inspect
import socket
import subprocess
from types import SimpleNamespace

import pytest
import requests

PROBE = "kb23-probe ops@example.invalid"


class _Resp:
    status_code = 200
    headers: dict = {}
    text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return {}


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", PROBE)
    return PROBE


@pytest.fixture
def captured(monkeypatch):
    """Capture the headers of module-level ``requests.get`` calls."""
    seen: list[dict] = []

    def get(url, headers=None, **kw):
        seen.append(dict(headers or {}))
        return _Resp()

    monkeypatch.setattr(requests, "get", get)
    return seen


@pytest.mark.parametrize(
    ("value", "expected"),
    [(PROBE, PROBE), ("  " + PROBE + " ", PROBE), ("", "dflt"), ("   ", "dflt")],
)
def test_helper_uses_the_setting_else_the_callers_default(monkeypatch, value, expected):
    from gotham.infrastructure.config.settings import sec_user_agent_or

    monkeypatch.setenv("SEC_USER_AGENT", value)
    assert sec_user_agent_or("dflt") == expected
    monkeypatch.delenv("SEC_USER_AGENT")
    assert sec_user_agent_or("dflt") == "dflt"


def test_submissions_client_and_url_detector(probe, monkeypatch):
    from gotham.infrastructure.sec.submissions import SECAPIClient
    from gotham.infrastructure.sec.url_detector import SECURLDetector

    monkeypatch.setattr(SECAPIClient, "_load_ticker_mappings", lambda self: None)
    client = SECAPIClient()
    assert client.session.headers["User-Agent"] == PROBE
    assert client.url_detector.session.headers["User-Agent"] == PROBE
    assert SECURLDetector().session.headers["User-Agent"] == PROBE
    # an explicit argument still wins
    assert SECAPIClient(user_agent="x y@z").session.headers["User-Agent"] == "x y@z"


def test_submissions_client_default_when_unset(monkeypatch):
    from gotham.infrastructure.sec.submissions import SECAPIClient

    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setattr(SECAPIClient, "_load_ticker_mappings", lambda self: None)
    assert SECAPIClient().session.headers["User-Agent"] == DEFAULT_SEC_USER_AGENT


def test_ticker_resolvers(probe, captured, monkeypatch):
    from gotham.infrastructure.sec import ticker_resolver
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda *a, **k: None)
    for name in list(vars(ticker_resolver)):
        if name.startswith("_cik_to_ticker") or name.startswith("_ticker_to_cik"):
            value = getattr(ticker_resolver, name)
            if isinstance(value, dict):
                monkeypatch.setattr(ticker_resolver, name, {})
    monkeypatch.setattr(
        ticker_resolver, "_apply_mongo_overrides", lambda: False, raising=False
    )
    ticker_resolver._load_unlocked()
    ticker_resolver._fetch_from_sec()
    assert [h["User-Agent"] for h in captured] == [PROBE, PROBE]


def test_edgar_client(probe, captured, monkeypatch):
    from gotham.infrastructure.sec import edgar

    monkeypatch.setattr(edgar._EDGAR_RATE_LIMITER, "acquire", lambda *a, **k: None)
    edgar._edgar_get("https://data.sec.gov/submissions/CIK0000000001.json")
    assert captured[0]["User-Agent"] == PROBE
    assert captured[0]["Accept-Encoding"] == "gzip, deflate"


def test_document_fetch_sec_requests(probe, monkeypatch):
    from gotham.infrastructure.documents import http_fetch

    seen = []
    monkeypatch.setattr(
        http_fetch, "_request", lambda m, u, *, headers: seen.append(headers) or _Resp()
    )
    http_fetch.get("https://www.sec.gov/x", sec=True)
    http_fetch.get_binary("https://www.sec.gov/x.pdf", sec=True)
    http_fetch.get("https://ir.acme.com/x")  # not SEC: browser headers kept
    assert [h["User-Agent"] for h in seen[:2]] == [PROBE, PROBE]
    assert seen[2]["User-Agent"] == http_fetch.BROWSER_HEADERS["User-Agent"]


def test_curl_sec_fetch(probe, monkeypatch):
    from gotham.infrastructure.documents import browser_fetch, url_policy

    def resolve(host, port, *a, **k):
        if host != "www.sec.gov":
            raise socket.gaierror("nope")
        return [(socket.AF_INET, 1, 6, "", ("23.33.96.92", port))]

    monkeypatch.setattr(
        browser_fetch, "default_policy", lambda: url_policy.UrlPolicy(resolver=resolve)
    )
    commands = []

    def run(cmd, **kw):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"%PDF", b"")

    monkeypatch.setattr(browser_fetch.subprocess, "run", run)
    assert browser_fetch.fetch_binary_curl("https://www.sec.gov/q.pdf", sec=True)
    cmd = commands[0]
    assert cmd[cmd.index("--user-agent") + 1] == PROBE


def test_xbrl_directory_lookup(probe, captured):
    from gotham.infrastructure.xbrl.statement_processor import (
        EnhancedFinancialStatementProcessor as P,
    )

    fake_self = SimpleNamespace(_discover_files_from_directory=lambda *a, **k: "u")
    P._resolve_optimal_xbrl_url(
        fake_self,
        "https://www.sec.gov/Archives/edgar/data/1/000000000124000001/",
        "0000000001",
        "0000000001-24-000001",
    )
    assert captured[0]["User-Agent"] == PROBE


def test_gate_asset_fetch_uses_the_setting():
    """The gate fetches SEC rendering assets inside a Playwright route
    handler (exercised by the Chromium gate tests); here: its header source."""
    from gotham.infrastructure.verification import sec_html_gate

    src = inspect.getsource(sec_html_gate._render_dom_snapshot)
    assert 'headers={"User-Agent": "statements@colab.net"}' not in src
    assert "sec_user_agent_or()" in src  # D-132: the one shared default


def test_d132_one_default_user_agent_everywhere(monkeypatch):
    """F8/D-132: with SEC_USER_AGENT unset, every SEC caller sends the same
    default instead of five different ones."""
    from gotham.infrastructure.config.settings import sec_user_agent_or
    from gotham.infrastructure.documents import http_fetch
    from gotham.infrastructure.sec import edgar

    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    assert sec_user_agent_or() == DEFAULT_SEC_USER_AGENT
    assert edgar._sec_headers()["User-Agent"] == DEFAULT_SEC_USER_AGENT
    assert http_fetch.SEC_HEADERS["User-Agent"] == DEFAULT_SEC_USER_AGENT
