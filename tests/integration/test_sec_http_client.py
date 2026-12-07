"""EDGAR client request behaviour (the shared SEC limiter, KB-27; retries) using ``FakeHttp``.

The unused ``SecHttpClient`` and its tests were deleted (F7, D-121)."""

from __future__ import annotations


from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter
from tests.support.fakes import FakeResponse


def test_kb27_fixed_one_sec_bucket_paced_by_edgar_rate_limit() -> None:
    """KB-27 (D-131): EDGAR used its own 8 req/s bucket beside the filings one,
    so one process could send 16 req/s to SEC. Now every SEC caller shares one
    bucket; EDGAR_RATE_LIMIT sets its rate (default 8, invalid -> 8)."""
    import os
    import subprocess
    import sys

    from gotham.infrastructure.sec import edgar

    assert edgar._EDGAR_RATE_LIMITER is _global_rate_limiter
    assert _global_rate_limiter._rate == 8.0
    probe = (
        "from gotham.infrastructure.sec import edgar, rate_limiter as r;"
        "print(edgar._EDGAR_RATE_LIMITER is r._global_rate_limiter, r._global_rate_limiter._rate)"
    )
    for value, expected in (
        ("3", "True 3.0"),
        ("nope", "True 8.0"),
        ("-1", "True 8.0"),
    ):
        env = {**os.environ, "EDGAR_RATE_LIMIT": value}
        out = subprocess.run(
            [sys.executable, "-c", probe], env=env, capture_output=True, text=True
        )
        assert out.stdout.strip().splitlines()[-1] == expected, out.stderr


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
