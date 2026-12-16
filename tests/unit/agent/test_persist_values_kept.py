"""D-224: every value is saved, whether or not a filing cell matches it."""

from __future__ import annotations

from types import SimpleNamespace

from gotham.application.filings.steps.persist import make_persist_node


def _persist(html_text, **extra):
    class Service:
        written = None

        def persist_statement_bundle(self, bundle, **kwargs):
            self.written = bundle
            return True

    service = Service()
    bundle = SimpleNamespace(
        statement_type="cashflow",
        form_type="10-Q",
        reporting_period={"fiscal_year": 2024, "quarter": 2},
        concepts=[{"concept": "us-gaap:NetCashFlow", "value": 10}],
        comparative_periods=[],
        values=[],
    )
    out = make_persist_node(service)(
        {
            "bundles": [bundle],
            "html_text": html_text,
            "write_plan": {"action": "write", "statements": ["cashflow"]},
            **extra,
        }
    )
    return out, service


def test_a_missing_filing_page_is_a_failed_download():
    out, service = _persist(None)
    assert out["status"] == "failed"
    assert "could not be downloaded" in out["error"]
    assert service.written is None


def test_values_are_saved_when_the_page_cannot_be_read_for_signs():
    out, service = _persist("<html><script>x=1</script><table></table></html>")
    assert out["status"] == "saved"
    assert service.written.concepts[0]["value"] == 10
    assert out["sec_sign_verification"] == {"verified": 0}


def test_a_replace_is_refused_when_a_quarter_could_not_be_rebuilt():
    called = []
    out, service = _persist(
        "<html><table></table></html>",
        pre_write_hook=lambda: called.append(True),
    )
    assert out["status"] == "failed"
    assert "year-to-date" in out["error"]
    assert not called and service.written is None
