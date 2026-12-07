"""Integration: SEC HTTP client (faked transport) and credential handling.

The repo has no user authentication of its own; its "auth" surface is
(1) LLM provider API keys and (2) the SEC User-Agent identity required by
SEC fair-access rules.  Both are pinned here.  HTTP is served by FakeHttp, so
nothing leaves the machine.
"""

from __future__ import annotations

import threading

import pytest
import requests

from tests.support.fakes import FakeResponse

SUBMISSIONS = {
    "cik": "320193",
    "name": "Apple Inc.",
    "tickers": ["AAPL"],
    "fiscalYearEnd": "0930",
    "sic": "3571",
    "sicDescription": "Electronic Computers",
    "filings": {
        "recent": {
            "accessionNumber": [
                "0000320193-24-000123",
                "0000320193-24-000081",
                "0000320193-24-000050",
            ],
            "filingDate": ["2024-11-01", "2024-08-02", "2024-05-03"],
            "reportDate": ["2024-09-28", "2024-06-29", "2024-03-30"],
            "form": ["10-K", "10-Q", "8-K"],
            "primaryDocument": ["aapl-20240928.htm", "aapl-20240629.htm", "ex99.htm"],
            "isXBRL": [1, 1, 0],
            "isInlineXBRL": [1, 1, 0],
        },
        "files": [],
    },
}


@pytest.fixture
def sec(fake_http, monkeypatch):
    from gotham.infrastructure.sec import ticker_resolver
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

    fake_http.json(
        "https://www.sec.gov/files/company_tickers.json",
        {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}},
    )
    fake_http.json("https://data.sec.gov/submissions/CIK0000320193.json", SUBMISSIONS)
    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda *a, **k: None)
    for name in list(vars(ticker_resolver)):
        if name.startswith("_cik_to_ticker") or name in ("_loaded",):
            monkeypatch.setattr(
                ticker_resolver,
                name,
                type(getattr(ticker_resolver, name))()
                if not isinstance(getattr(ticker_resolver, name), bool)
                else False,
            )
    from gotham.infrastructure.sec.submissions import SECAPIClient

    return SECAPIClient(), fake_http


def test_submissions_are_parsed_and_filtered(sec):
    client, http = sec
    info, filings = client.get_company_submissions("320193", start_year=2024)
    assert info is not None
    summary = {
        "info_keys": sorted(info),
        "forms": [f.get("form") or f.get("form_type") for f in filings],
        "first": {k: filings[0].get(k) for k in sorted(filings[0])[:12]}
        if filings
        else None,
    }
    from tests.support.golden import assert_golden_json

    assert_golden_json("integration/sec_submissions_parsed.json", summary)


def test_kb23_fixed_requests_carry_sec_user_agent(sec):
    """KB-23 (D-115): SECAPIClient sends SEC_USER_AGENT (set in the test env)."""
    import os

    client, http = sec
    client.get_company_submissions("320193")
    assert any("submissions" in r["url"] for r in http.requests)
    assert client.session.headers["User-Agent"] == os.environ["SEC_USER_AGENT"]


def test_http_429_is_not_retried_and_returns_none(fake_http, monkeypatch):
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter
    from gotham.infrastructure.sec.submissions import SECAPIClient

    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda *a, **k: None)
    fake_http.json("https://www.sec.gov/files/company_tickers.json", {})
    fake_http.add(
        "GET", "https://data.sec.gov/submissions/", FakeResponse(429, b"slow down")
    )
    client = SECAPIClient()
    assert client.get_company_submissions("1") == (None, [])
    assert sum("submissions" in r["url"] for r in fake_http.requests) == 1


def test_connection_errors_are_retried_with_backoff(fake_http, monkeypatch):
    from gotham.infrastructure.sec import submissions as sec_client
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda *a, **k: None)
    sleeps = []
    me = threading.get_ident()
    real_sleep = sec_client.time.sleep

    def sleep(seconds):
        # time.sleep is process-wide: a thread left by another test may call it
        if threading.get_ident() == me:
            sleeps.append(seconds)
        else:
            real_sleep(seconds)

    monkeypatch.setattr(sec_client.time, "sleep", sleep)
    fake_http.json("https://www.sec.gov/files/company_tickers.json", {})

    def boom(url, kw):
        raise requests.exceptions.ConnectionError("reset")

    fake_http.add("GET", "https://data.sec.gov/submissions/", boom)
    assert sec_client.SECAPIClient().get_company_submissions("1") == (None, [])
    assert sleeps == [1.0, 2.0]


# ── LLM provider credentials ─────────────────────────────────────────────────


@pytest.mark.parametrize("profile", ["filings", "earnings"])
def test_missing_deepseek_key_fails_at_build_time(profile, monkeypatch):
    from gotham.infrastructure.config import earnings as earnings_cfg
    from gotham.infrastructure.config import filings as filings_cfg
    from gotham.infrastructure.llm.factory import build_chat_llm

    cfg = filings_cfg if profile == "filings" else earnings_cfg
    monkeypatch.setattr(cfg, "DEEPSEEK_API_KEY", "")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        build_chat_llm(profile=profile)


@pytest.mark.parametrize("profile", ["filings", "earnings"])
def test_gemini_provider_cannot_build_an_agent_model(profile, monkeypatch):
    """A ConfigError since HAR-16 (D-93): never retried, never "no result"."""
    from gotham.domain.errors import ConfigError
    from gotham.infrastructure.llm.factory import build_chat_llm

    with pytest.raises(ConfigError, match="gemini"):
        build_chat_llm(profile=profile, provider="gemini")


def test_filings_agent_requires_model_name(monkeypatch):
    from gotham.infrastructure.config import filings as config

    monkeypatch.setattr(config, "MODEL_NAME", "")
    with pytest.raises(ValueError, match="MODEL_NAME"):
        config.get_model_name("deepseek")


def test_earnings_model_ids_have_hardcoded_defaults():
    """EA falls back to built-in model ids; FA requires MODEL_NAME (audit DUP-3)."""
    from gotham.infrastructure.config import earnings as config

    assert_values = {
        k: getattr(config, k)
        for k in ("DEEPSEEK_MODEL", "GROQ_MODEL", "OLLAMA_MODEL", "GEMINI_MODEL")
    }
    from tests.support.golden import assert_golden_json

    assert_golden_json("integration/earnings_model_defaults.json", assert_values)
