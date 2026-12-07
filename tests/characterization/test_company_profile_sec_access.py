"""Characterization: the company profile's SEC requests (C12b).

What reaches SEC (the User-Agent) and where cached filing HTML is read from,
for each environment, seen from the caller. Before C12 the module read
``SEC_USER_AGENT`` (at import) and ``SEC_HTML_DOWNLOAD_PATH`` itself; since
C12 the interface passes them in (``interface.composition.
company_profile_kwargs``, D-68). The test runs the same way on both.
"""

from __future__ import annotations

from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT

import importlib

import pytest

UNSET = object()


def _patch_get(monkeypatch, fake_get):
    """Since F2 (D-137) the module reaches HTTP through the ``HttpGateway``
    adapter the interface passes in; before, it called ``requests`` itself."""
    import requests

    monkeypatch.setattr(requests, "get", fake_get)


def _kwargs(html_dir=None):
    try:
        from gotham.interface.composition import company_profile_kwargs
    except ImportError:  # before C12: the module read the environment itself
        return {"html_dir": html_dir} if html_dir else {}
    return company_profile_kwargs(html_dir=html_dir)


@pytest.fixture
def cp(monkeypatch):
    import gotham.application.company_profile.agent as mod

    def load(ua):
        if ua is UNSET:
            monkeypatch.delenv("SEC_USER_AGENT", raising=False)
        else:
            monkeypatch.setenv("SEC_USER_AGENT", ua)
        return importlib.reload(mod)

    yield load
    monkeypatch.undo()
    importlib.reload(mod)


class _Resp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.text, self._data = status, text, data or {}

    def json(self):
        return self._data


@pytest.mark.parametrize(
    ("ua", "expected"),
    [
        (UNSET, DEFAULT_SEC_USER_AGENT),  # D-132
        ("", ""),
        ("Test Org ops@example.invalid", "Test Org ops@example.invalid"),
    ],
)
def test_user_agent_sent_to_sec(cp, monkeypatch, ua, expected):
    mod = cp(ua)
    seen = []

    def fake_get(url, headers, timeout):
        seen.append((url.split("/")[2], headers, timeout))
        return _Resp(404)

    _patch_get(monkeypatch, fake_get)
    kw = _kwargs()
    dei_kw = {k: v for k, v in kw.items() if k in ("user_agent", "http")}
    assert mod.extract_latest_dei_from_companyfacts("320193", **dei_kw) == {}
    assert (
        mod._load_filing_html("320193", "0000320193-24-000001", "a.htm", **kw) is None
    )
    assert seen == [
        (
            "data.sec.gov",
            {"User-Agent": expected, "Accept-Encoding": "gzip, deflate"},
            20,
        ),
        (
            "www.sec.gov",
            {"User-Agent": expected, "Accept-Encoding": "gzip, deflate"},
            30,
        ),
    ]


@pytest.mark.parametrize(
    ("env_dir", "explicit", "expected"),
    [
        ("env", None, "from env"),
        ("env", "explicit", "from explicit"),
        (UNSET, "explicit", "from explicit"),
        (UNSET, None, "fetched"),
        ("", None, "fetched"),
    ],
)
def test_cached_html_location(cp, monkeypatch, tmp_path, env_dir, explicit, expected):
    mod = cp(UNSET)
    dirs = {"env": tmp_path / "env", "explicit": tmp_path / "explicit"}
    for name, d in dirs.items():
        (d / "AAPL").mkdir(parents=True)
        (d / "AAPL" / "0000320193-24-000001.htm").write_text(f"from {name}")
    if env_dir is UNSET:
        monkeypatch.delenv("SEC_HTML_DOWNLOAD_PATH", raising=False)
    else:
        monkeypatch.setenv("SEC_HTML_DOWNLOAD_PATH", str(dirs.get(env_dir, "")))
    _patch_get(monkeypatch, lambda url, headers, timeout: _Resp(200, "fetched"))
    kw = _kwargs(str(dirs[explicit]) if explicit else None)
    assert (
        mod._load_filing_html("320193", "0000320193-24-000001", "a.htm", **kw)
        == expected
    )
