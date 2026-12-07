"""Characterization: the restatement evidence's two settings (C12b).

The User-Agent on its SEC requests and the ``RESTATEMENT_LLM_VERIFY`` gate,
for each environment, as the normalization service sees them. Before C12
the module read the environment itself; since C12 the service passes the
values from ``infrastructure/config/normalization.py`` (D-68). The test runs
the same way on both.
"""

from __future__ import annotations

from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT

import pytest

from gotham.application.normalization.restatements import evidence as ev

UNSET = object()


def _service_kwargs():
    try:
        from gotham.infrastructure.config.normalization import (
            restatement_llm_verify_enabled,
            sec_user_agent,
        )
    except ImportError:  # before C12: the module read the environment itself
        return {}, {}
    kw = {"user_agent": sec_user_agent()}
    try:  # F2 (D-138): the service passes its HTTP gateway
        from gotham.infrastructure.documents.http_gateway import RequestsHttpGateway

        kw["http"] = RequestsHttpGateway()
    except ImportError:
        pass
    return kw, {"llm_verify_enabled": restatement_llm_verify_enabled()}


def _env(monkeypatch, name, value):
    if value is UNSET:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)


class _Resp:
    status_code = 200
    text = "<html>doc</html>"

    def json(self):
        return {"directory": {"item": [{"name": "doc.htm", "size": 5}]}}


@pytest.mark.parametrize(
    ("ua", "expected"),
    [
        (UNSET, DEFAULT_SEC_USER_AGENT),  # D-132
        ("", DEFAULT_SEC_USER_AGENT),
        ("Org x@y.z", "Org x@y.z"),
    ],
)
def test_user_agent_on_sec_requests(monkeypatch, ua, expected):
    _env(monkeypatch, "SEC_USER_AGENT", ua)
    seen = []

    def fake_get(url, headers, timeout):
        seen.append((url.rsplit("/", 1)[-1], headers["User-Agent"], timeout))
        return _Resp()

    import requests

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(ev, "_SEC_HTML_CACHE", {})
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda: None)
    ua_kw, _ = _service_kwargs()
    assert (
        ev.fetch_sec_filing_html("320193", "0000320193-24-000009", **ua_kw)
        == "<html>doc</html>"
    )
    assert seen == [("index.json", expected, 15), ("doc.htm", expected, 25)]


@pytest.mark.parametrize(
    ("flag", "builds_llm"),
    [
        (UNSET, True),
        ("1", True),
        (" OFF ", False),
        ("no", False),
        ("false", False),
        ("0", False),
        ("yes", True),
    ],
)
def test_llm_verification_gate(monkeypatch, flag, builds_llm):
    _env(monkeypatch, "RESTATEMENT_LLM_VERIFY", flag)
    built = []

    def fake_build(**kw):
        built.append(kw)
        raise RuntimeError("no llm in tests")

    from gotham.infrastructure.llm import factory

    monkeypatch.setattr(factory, "build_filings_llm", fake_build)
    _, gate_kw = _service_kwargs()
    out = ev.verify_revision_with_llm(
        concept="us-gaap:Revenues",
        label="Revenue",
        period_end="2024-09-28",
        original_value=1.0,
        latest_value=2.0,
        original_filing_date=None,
        revising_form_type="10-K",
        revising_accession=None,
        revising_filing_date=None,
        excerpts="restated revenue",
        deterministic_fallback=None,
        **gate_kw,
    )
    assert out is None
    assert bool(built) is builds_llm
