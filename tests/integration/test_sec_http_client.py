"""Request-sequence tests for C3 ``SecHttpClient`` using ``FakeHttp``."""

from __future__ import annotations

import pytest
import requests

from gotham.infrastructure.sec.http import SecHttpClient
from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter
from tests.support.fakes import FakeResponse


def test_sec_http_client_uses_shared_limiter_and_per_caller_ua(
    fake_http, monkeypatch
) -> None:
    acquires: list[int] = []
    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda: acquires.append(1))
    fake_http.json(
        "https://data.sec.gov/submissions/CIK0000320193.json", {"cik": "320193"}
    )

    client = SecHttpClient(user_agent="custom-caller contact@example.com")
    assert client.rate_limiter is _global_rate_limiter

    data = client.get_json("https://data.sec.gov/submissions/CIK0000320193.json")
    assert data == {"cik": "320193"}
    assert len(acquires) == 1
    assert len(fake_http.requests) == 1
    assert (
        fake_http.requests[0]["headers"]["User-Agent"]
        == "custom-caller contact@example.com"
    )
    assert fake_http.requests[0]["headers"]["Accept-Encoding"] == "gzip, deflate"


def test_sec_http_client_retries_429_and_503_then_succeeds(
    fake_http, monkeypatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda: None)
    url = "https://www.sec.gov/Archives/edgar/data/320193/test.htm"
    responses = iter(
        [
            FakeResponse(status_code=429, headers={"Retry-After": "2"}),
            FakeResponse(status_code=503),
            FakeResponse(status_code=200, body=b"<html>ok</html>"),
        ]
    )
    fake_http.add("GET", url, lambda _u, _k: next(responses))

    client = SecHttpClient(
        user_agent="retry-caller contact@example.com",
        max_retries=3,
        backoff_base=0.5,
        sleep_fn=sleeps.append,
    )
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp.text == "<html>ok</html>"
    assert len(fake_http.requests) == 3
    assert sleeps == [2.0, 1.0]


def test_sec_http_client_does_not_retry_404(fake_http, monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda: None)
    url = "https://www.sec.gov/Archives/edgar/data/320193/missing.htm"
    fake_http.add("GET", url, FakeResponse(status_code=404))

    client = SecHttpClient(
        user_agent="caller contact@example.com",
        max_retries=3,
        sleep_fn=sleeps.append,
    )
    with pytest.raises(requests.HTTPError):
        client.get_json(url)
    assert len(fake_http.requests) == 1
    assert sleeps == []


def test_edgar_get_uses_shared_limiter_and_retries_429(fake_http, monkeypatch) -> None:
    from gotham.infrastructure.sec import edgar

    assert edgar._EDGAR_RATE_LIMITER is _global_rate_limiter
    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda: None)
    monkeypatch.setattr(edgar._time, "sleep", lambda _s: None)

    url = "https://data.sec.gov/submissions/CIK0000320193.json"
    responses = iter(
        [
            FakeResponse(status_code=429),
            FakeResponse(status_code=200, body=b'{"ok": true}'),
        ]
    )
    fake_http.add("GET", url, lambda _u, _k: next(responses))

    resp = edgar._edgar_get(url)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert len(fake_http.requests) == 2
