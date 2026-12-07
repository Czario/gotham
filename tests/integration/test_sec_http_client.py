"""EDGAR client request behaviour (its own limiter, KB-27; retries) using ``FakeHttp``.

The unused ``SecHttpClient`` and its tests were deleted (F7, D-121)."""

from __future__ import annotations


from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter
from tests.support.fakes import FakeResponse


def test_edgar_keeps_its_own_limiter_paced_by_edgar_rate_limit() -> None:
    """Before C3 the earnings EDGAR client had its own bucket, rate from
    EDGAR_RATE_LIMIT (default 8/s), separate from the filings SEC limiter.
    Merging them changes throughput: a Stage 5 decision, not a refactor."""
    import os
    import subprocess
    import sys

    from gotham.infrastructure.sec import edgar

    assert edgar._EDGAR_RATE_LIMITER is not _global_rate_limiter
    assert edgar._EDGAR_RATE_LIMITER._rate == 8.0
    probe = (
        "from gotham.infrastructure.sec import edgar;"
        "print(edgar._EDGAR_RATE_LIMITER._rate)"
    )
    env = {**os.environ, "EDGAR_RATE_LIMIT": "3"}
    out = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True
    )
    assert out.stdout.strip().splitlines()[-1] == "3.0", out.stderr


def test_edgar_get_retries_429(fake_http, monkeypatch) -> None:
    from gotham.infrastructure.sec import edgar

    monkeypatch.setattr(edgar._EDGAR_RATE_LIMITER, "acquire", lambda: None)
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
