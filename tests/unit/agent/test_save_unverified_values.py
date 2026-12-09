"""D-170: a value the SEC gate cannot verify is still saved, marked unverified."""

from __future__ import annotations

from types import SimpleNamespace

from gotham.application.filings.steps.persist import make_persist_node
from gotham.domain.statements.derivation import (
    derivation,
    derivation_is_unverified,
    evidence_of,
)
from gotham.infrastructure.verification.sec_html_gate import (
    SecHtmlSignVerifier,
    UnavailableHtmlVerifier,
    verify_statement_bundle,
)

HTML = """
<xbrli:context id="current"><xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<table><tr><td>Operating cash flow</td>
  <td>(<ix:nonFraction id="f1" name="us-gaap:CashFlow" contextRef="current" scale="3">1,234</ix:nonFraction>)</td>
</tr></table>
"""


def _bundle(*concepts):
    return SimpleNamespace(
        statement_type="income",
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=list(concepts),
        comparative_periods=[],
        values=[],
    )


def _verified():
    return {
        "concept": "us-gaap:CashFlow",
        "fact_id": "f1",
        "context_id": "current",
        "value": 1_234_000,
    }


def test_a_value_with_no_matching_cell_is_kept_and_marked():
    missing = {"concept": "us-gaap:Missing", "value": 42}
    bundle = _bundle(_verified(), missing)
    result = verify_statement_bundle(
        bundle, SecHtmlSignVerifier(HTML), keep_unverified=True
    )
    assert result["verified"] == 1 and result["withheld"] == []
    assert [u["concept"] for u in result["unverified"]] == ["us-gaap:Missing"]
    assert bundle.concepts[0]["value"] == -1_234_000  # verified: the cell's sign
    assert "sec_verification" not in bundle.concepts[0]
    assert missing["value"] == 42
    assert missing["sec_verification"]["status"] == "unverified"
    assert missing["sec_verification"]["reason"]


def test_without_the_option_the_gate_still_withholds():
    missing = {"concept": "us-gaap:Missing", "value": 42}
    result = verify_statement_bundle(_bundle(missing), SecHtmlSignVerifier(HTML))
    assert len(result["withheld"]) == 1 and missing["value"] is None


def test_an_unverified_xbrl_value_takes_its_sign_from_a_negated_label():
    item = {
        "concept": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
        "fact_id": "nope",
        "context_id": "current",
        "value": 500,
        "preferred_label_role": "http://www.xbrl.org/2003/role/negatedLabel",
    }
    verify_statement_bundle(
        _bundle(item), UnavailableHtmlVerifier("no HTML"), keep_unverified=True
    )
    assert item["value"] == -500
    assert item["sec_verification"]["sign_from"] == "xbrl_negated_label"


def test_segments_and_comparatives_are_kept_too():
    dim = {"fact_id": "x", "context_id": "seg", "value": 7}
    item = {**_verified(), "dimensional_facts": [dim]}
    comp = {"concept": "us-gaap:CashFlow", "fact_id": "y", "value": 9}
    bundle = _bundle(item)
    bundle.comparative_periods = [
        {"period_kind": "ytd_6m", "reporting_period": {}, "concepts": [comp]}
    ]
    verify_statement_bundle(bundle, SecHtmlSignVerifier(HTML), keep_unverified=True)
    assert item["dimensional_facts"] == [dim]
    assert bundle.comparative_periods[0]["concepts"] == [comp]
    assert comp["sec_verification"]["status"] == "unverified"


def _persist(html_text):
    class Service:
        written = None

        def persist_statement_bundle(self, bundle, **kwargs):
            self.written = bundle
            return True

    service = Service()
    out = make_persist_node(service)(
        {
            "bundles": [_bundle({"concept": "us-gaap:Revenues", "value": 10})],
            "html_text": html_text,
            "write_plan": {"action": "write", "statements": ["income"]},
        }
    )
    return out, service


def test_persist_fails_when_the_filing_html_is_missing(monkeypatch):
    # EDGAR always serves the filing page: a missing one is a failed download,
    # so nothing is saved and a rerun retries it.
    import gotham.infrastructure.config.filings as config

    monkeypatch.setattr(config, "SAVE_UNVERIFIED_VALUES", True)
    out, service = _persist(None)
    assert out["status"] == "failed"
    assert "could not be downloaded" in out["error"]
    assert service.written is None


def test_persist_saves_unverified_when_the_html_cannot_be_checked(monkeypatch):
    import gotham.infrastructure.config.filings as config

    monkeypatch.setattr(config, "SAVE_UNVERIFIED_VALUES", True)
    # a page that is there but cannot be verified (inline script)
    out, service = _persist("<html><script>x=1</script><table></table></html>")
    assert out["status"] == "saved"
    assert service.written.concepts[0]["value"] == 10
    assert len(out["sec_sign_verification"]["unverified"]) == 1


def test_a_value_derived_from_an_unverified_input_is_written_and_says_so():
    stored = {"value": 5, "sec_verification": {"status": "unverified", "reason": "r"}}
    verified = {"value": 3, "sec_html_sign": {"fact_id": "f1"}}
    record = derivation(
        "q4",
        [
            {"value": 5, "evidence": evidence_of(stored)},
            {"value": 3, "evidence": evidence_of(verified)},
        ],
    )
    assert record is not None
    assert derivation_is_unverified(record)
    assert not derivation_is_unverified(
        derivation("q4", [{"value": 3, "evidence": evidence_of(verified)}])
    )
    # a value with no evidence and no marker is still not usable
    assert (
        derivation("q4", [{"value": 1, "evidence": evidence_of({"value": 1})}]) is None
    )


def test_checking_a_value_twice_does_not_flip_its_sign_twice():
    item = {
        "concept": "us-gaap:PaymentsToAcquireBusinesses",
        "fact_id": "nope",
        "value": 500,
        "preferred_label_role": "negatedTerseLabel",
    }
    for _ in range(2):  # persist step, then the service at write time
        verify_statement_bundle(
            _bundle(item), UnavailableHtmlVerifier("no HTML"), keep_unverified=True
        )
    assert item["value"] == -500
