"""Arelle fetches filing schemas from SEC with our User-Agent (D-159).

Arelle's own default ("Email/NotRegistered@arelle.org") is refused by SEC
with 403 Forbidden, so a worker with a cold Arelle cache loaded 0 facts.
"""

from __future__ import annotations

from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor


def test_arelle_uses_sec_user_agent(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "TestCo admin@example.com")
    ext = FlexibleXBRLExtractor()
    assert ext.ctrl.webCache.httpUserAgent == "TestCo admin@example.com"


def test_arelle_falls_back_to_default_sec_user_agent(monkeypatch):
    from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT

    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    ext = FlexibleXBRLExtractor()
    assert ext.ctrl.webCache.httpUserAgent == DEFAULT_SEC_USER_AGENT
    assert "NotRegistered" not in ext.ctrl.webCache.httpUserAgent


def test_url_detector_validates_with_its_user_agent(monkeypatch):
    from arelle import ModelManager

    from gotham.infrastructure.sec.url_detector import SECURLDetector

    seen: list[str] = []

    class Stop(Exception):
        pass

    def fake_load(self, url, *args, **kwargs):
        seen.append(self.cntlr.webCache.httpUserAgent)
        raise Stop

    monkeypatch.setattr(ModelManager.ModelManager, "load", fake_load)
    det = SECURLDetector(user_agent="TestCo admin@example.com")
    assert det._validate_xbrl_instance("https://www.sec.gov/x.xml") is False
    assert seen == ["TestCo admin@example.com"]
