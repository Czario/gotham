from __future__ import annotations

import math
import pytest
from types import SimpleNamespace

from gotham.infrastructure.verification.sec_html_gate import (
    SecHtmlSignVerifier,
    SignVerificationError,
    verify_statement_bundle,
)
from gotham.application.filings.steps.persist import make_persist_node


@pytest.fixture
def strict_gate(monkeypatch):
    """The gate before D-170: unverified values are withheld."""
    import gotham.infrastructure.config.filings as config

    monkeypatch.setattr(config, "SAVE_UNVERIFIED_VALUES", False)


HTML = """
<xbrli:context id="current"><xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:context id="prior"><xbrli:period><xbrli:startDate>2023-01-01</xbrli:startDate><xbrli:endDate>2023-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:context id="segment" xmlns:x="urn:example"><xbrli:entity><xbrli:segment><xbrldi:explicitMember dimension="x:SegmentAxis">x:SegmentMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<table>
  <tr><td>Operating cash flow</td>
    <td>(<ix:nonFraction id="f1" name="us-gaap:CashFlow" contextRef="current"
        scale="3">1,234</ix:nonFraction>)</td>
    <td><ix:nonFraction id="f2" name="us-gaap:CashFlow" contextRef="prior"
        scale="3">1,234</ix:nonFraction></td>
  </tr>
  <tr><td>Segment A</td><td>(</td><td>
    <ix:nonFraction id="f3" name="us-gaap:CashFlow" contextRef="segment"
        scale="3">1,234</ix:nonFraction></td><td>)</td>
  </tr>
</table>
"""


@pytest.mark.parametrize(
    ("fact_id", "context", "expected"),
    [
        ("f1", "current", -1_234_000.0),
        ("f2", "prior", 1_234_000.0),
        ("f3", "segment", -1_234_000.0),
    ],
)
def test_verifies_the_exact_period_and_dimension_cell(fact_id, context, expected):
    match = SecHtmlSignVerifier(HTML).verify(
        fact_id=fact_id, context_id=context, concept="us-gaap:CashFlow", value=1_234_000
    )
    assert match.value == expected


@pytest.mark.parametrize(
    ("fact_id", "context", "concept", "value"),
    [
        ("f1", "prior", "us-gaap:CashFlow", 1_234_000),
        ("f1", "current", "us-gaap:Other", 1_234_000),
        ("f1", "current", "us-gaap:CashFlow", 1_000),
        ("missing", "current", "us-gaap:CashFlow", 1_234_000),
        ("", "current", "us-gaap:CashFlow", 1_234_000),
    ],
)
def test_rejects_mismatched_identity_or_magnitude(fact_id, context, concept, value):
    with pytest.raises(SignVerificationError):
        SecHtmlSignVerifier(HTML).verify(
            fact_id=fact_id, context_id=context, concept=concept, value=value
        )


@pytest.mark.parametrize(
    "html",
    [
        HTML + HTML,
        HTML.replace("<table>", '<table style="display:none">', 1),
        "<style>.invisible { display: none }</style>"
        + HTML.replace("<table>", '<table class="invisible">', 1),
        HTML.replace("1,234</ix:nonFraction>)", "1,234</ix:nonFraction>", 1),
    ],
)
def test_rejects_duplicate_hidden_or_ambiguous_cells(html):
    with pytest.raises(SignVerificationError):
        SecHtmlSignVerifier(html).verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )


def test_rejects_stylesheet_and_hidden_split_parenthesis():
    with pytest.raises(SignVerificationError, match="stylesheet"):
        SecHtmlSignVerifier('<link rel="stylesheet" href="external.css">' + HTML)
    html = HTML.replace("<td>(</td>", '<td style="display:none">(</td>', 1)
    with pytest.raises(SignVerificationError):
        SecHtmlSignVerifier(html).verify(
            fact_id="f3",
            context_id="segment",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )


@pytest.mark.parametrize(
    "html",
    [
        '<script>document.body.innerHTML = ""</script>' + HTML,
        HTML.replace("<table>", '<table onload="this.remove()">', 1),
    ],
)
def test_rejects_script_dependent_presentation(html):
    with pytest.raises(SignVerificationError, match="inline scripts or event handlers"):
        SecHtmlSignVerifier(html)


@pytest.fixture
def sec_script(mocker):
    response = mocker.MagicMock()
    response.status_code = 200
    response.headers = {"Content-Type": "application/javascript"}
    response.__enter__.return_value = response
    session = mocker.MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = response
    mocker.patch(
        "gotham.infrastructure.verification.sec_html_gate.requests.Session",
        return_value=session,
    )

    def install(body):
        response.iter_content.return_value = [body]
        return session

    return install


def test_sandboxed_sec_script_can_render_without_changing_fact(sec_script):
    session = sec_script(b"document.title = 'SEC';")
    html = HTML + '<script src="/asset.js"></script>'
    assert (
        SecHtmlSignVerifier(html)
        .verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )
        .value
        == -1_234_000
    )
    session.get.assert_called_once()


def test_script_cannot_make_unapproved_requests(sec_script):
    session = sec_script(b"fetch('https://example.com/collect').catch(() => {});")
    with pytest.raises(SignVerificationError, match="blocked rendering"):
        SecHtmlSignVerifier(HTML + '<script src="/asset.js"></script>')
    session.get.assert_called_once()


def test_non_sec_script_is_not_fetched(mocker):
    session = mocker.patch(
        "gotham.infrastructure.verification.sec_html_gate.requests.Session"
    )
    with pytest.raises(SignVerificationError, match="blocked rendering"):
        SecHtmlSignVerifier(
            HTML + '<script src="https://example.com/script.js"></script>'
        )
    session.assert_not_called()


def test_script_cannot_change_reported_cell_without_rejection(sec_script):
    sec_script(b"document.getElementById('f1').parentElement.prepend('-');")
    verifier = SecHtmlSignVerifier(HTML + '<script src="/asset.js"></script>')
    with pytest.raises(SignVerificationError, match="rendered cell text"):
        verifier.verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )


def test_script_generated_adjacent_sign_is_rejected(sec_script):
    sec_script(
        b"const style=document.createElement('style');"
        b"style.textContent='td:first-child::after{content:\"-\"}';document.head.appendChild(style);"
    )
    verifier = SecHtmlSignVerifier(HTML + '<script src="/asset.js"></script>')
    with pytest.raises(SignVerificationError, match="visible"):
        verifier.verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )


def test_rejects_generated_or_separately_positioned_sign():
    with pytest.raises(SignVerificationError, match="generated content"):
        SecHtmlSignVerifier('<style>td::before { content: "-" }</style>' + HTML)
    html = HTML.replace("<td>(<ix:nonFraction", "<td>-</td><td>(<ix:nonFraction", 1)
    with pytest.raises(SignVerificationError, match="adjacent minus"):
        SecHtmlSignVerifier(html).verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )


def test_partially_transparent_numeric_text_remains_visible():
    html = HTML.replace("<table>", '<table style="opacity:0.5">', 1)
    assert (
        SecHtmlSignVerifier(html)
        .verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )
        .value
        == -1_234_000
    )


@pytest.mark.parametrize(
    "style",
    [
        "color:transparent",
        "filter:opacity(0)",
        "color:white;background-color:white",
        "color:white",
    ],
)
def test_rejects_browser_hidden_numeric_text(style):
    html = HTML.replace("<table>", f'<table style="{style}">', 1)
    with pytest.raises(SignVerificationError, match="visible"):
        SecHtmlSignVerifier(html).verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        )


def test_zero_is_verified_without_inheriting_other_signs():
    html = '<table><tr><td><ix:nonFraction id="zero" name="x:Value" contextRef="c">0</ix:nonFraction></td></tr></table>'
    assert (
        SecHtmlSignVerifier(html)
        .verify(fact_id="zero", context_id="c", concept="x:Value", value=0)
        .value
        == 0
    )


def test_verifies_rendered_html_loaded_from_a_local_file(tmp_path):
    from gotham.infrastructure.documents.mda import read_html_file

    filing = tmp_path / "filing.htm"
    filing.write_text(HTML, encoding="utf-8")
    verifier = SecHtmlSignVerifier(read_html_file(filing, max_bytes=None))
    assert (
        verifier.verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
        ).value
        == -1_234_000
    )


def test_parenthesized_zero_preserves_the_displayed_sign():
    html = (
        '<table><tr><td>(<ix:nonFraction id="zero" name="x:Value" '
        'contextRef="c">0</ix:nonFraction>)</td></tr></table>'
    )
    result = SecHtmlSignVerifier(html).verify(
        fact_id="zero",
        context_id="c",
        concept="x:Value",
        value=0,
    )
    assert math.copysign(1, result.value) == -1


@pytest.mark.parametrize(
    ("fact_id", "context", "period", "dimensions"),
    [
        ("f1", "current", {"end_date": "2023-12-31"}, {}),
        (
            "f1",
            "current",
            {"end_date": "2024-12-31"},
            {"x:SegmentAxis": "x:SegmentMember"},
        ),
        ("f3", "segment", {"end_date": "2024-12-31"}, {}),
        (
            "f3",
            "segment",
            {"end_date": "2024-12-31"},
            {"x:SegmentAxis": "x:OtherMember"},
        ),
    ],
)
def test_rejects_context_period_and_dimension_mismatches(
    fact_id, context, period, dimensions
):
    with pytest.raises(SignVerificationError):
        SecHtmlSignVerifier(HTML).verify(
            fact_id=fact_id,
            context_id=context,
            concept="us-gaap:CashFlow",
            value=1_234_000,
            reporting_period=period,
            form_type="10-K",
            statement_type="income",
            dimensions=dimensions,
        )


def test_rejects_ytd_context_for_standalone_quarter():
    with pytest.raises(SignVerificationError, match="quarterly duration"):
        SecHtmlSignVerifier(HTML).verify(
            fact_id="f1",
            context_id="current",
            concept="us-gaap:CashFlow",
            value=1_234_000,
            reporting_period={"end_date": "2024-12-31"},
            form_type="10-Q",
            statement_type="cashflow",
            dimensions={},
        )


def test_dimension_comparison_checks_namespace_not_just_local_names():
    html = HTML.replace(
        'xmlns:x="urn:example"', 'xmlns:x="urn:example" xmlns:y="urn:other"'
    )
    with pytest.raises(SignVerificationError, match="dimensions"):
        SecHtmlSignVerifier(html).verify(
            fact_id="f3",
            context_id="segment",
            concept="us-gaap:CashFlow",
            value=1_234_000,
            reporting_period={"end_date": "2024-12-31"},
            form_type="10-K",
            statement_type="income",
            dimensions={"y:SegmentAxis": "y:SegmentMember"},
        )


def test_unique_matching_uses_period_and_dimension_and_rejects_ambiguity():
    verifier = SecHtmlSignVerifier(HTML)
    kwargs = {
        "concept": "us-gaap:CashFlow",
        "value": 1_234_000,
        "reporting_period": {"end_date": "2024-12-31"},
        "form_type": "10-K",
        "statement_type": "income",
        "dimensions": {},
    }
    assert verifier.verify_unique(**kwargs).fact_id == "f1"
    duplicate = HTML.replace(
        "</table>",
        '<tr><td><ix:nonFraction id="f4" name="us-gaap:CashFlow" '
        'contextRef="current" scale="3">1,234</ix:nonFraction></td></tr></table>',
    )
    with pytest.raises(SignVerificationError, match="no unique"):
        SecHtmlSignVerifier(duplicate).verify_unique(**kwargs)


def test_bundle_withholds_unmatched_values_and_keeps_each_cell_sign():
    bundle = SimpleNamespace(
        statement_type="income",
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "f1",
                "context_id": "current",
                "value": 1_234_000,
                "dimensional_facts": [
                    {
                        "fact_id": "f3",
                        "context_id": "segment",
                        "value": 1_234_000,
                        "dimensions": {"x:SegmentAxis": "x:SegmentMember"},
                    },
                    {"fact_id": "missing", "context_id": "segment", "value": 1_234_000},
                ],
            }
        ],
        comparative_periods=[
            {
                "period_kind": "annual",
                "reporting_period": {"end_date": "2023-12-31"},
                "target_form_type": "10-K",
                "concepts": [
                    {
                        "concept": "us-gaap:CashFlow",
                        "fact_id": "f2",
                        "context_id": "prior",
                        "value": -1_234_000,
                    }
                ],
                "dimensional_facts": [],
            }
        ],
        values=[{"fact_id": "f1", "value": 1_234_000}],
    )
    result = verify_statement_bundle(bundle, SecHtmlSignVerifier(HTML))
    assert result["verified"] == 3
    assert len(result["withheld"]) == 1
    assert bundle.concepts[0]["value"] == -1_234_000
    assert len(bundle.concepts[0]["dimensional_facts"]) == 1
    assert bundle.concepts[0]["dimensional_facts"][0]["value"] == -1_234_000
    assert bundle.comparative_periods[0]["concepts"][0]["value"] == 1_234_000
    assert bundle.values[0]["value"] == -1_234_000


def test_persist_verifies_before_writing_and_withholds_unmatched_values(
    strict_gate,
):
    class Service:
        def persist_statement_bundle(self, bundle, *, source_html=None, **kwargs):
            self.written = bundle
            self.html = source_html
            return True

    service = Service()
    bundle = SimpleNamespace(
        statement_type="income",
        values=[],
        comparative_periods=[],
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "f1",
                "context_id": "current",
                "value": 1_234_000,
            },
            {"concept": "us-gaap:Missing", "value": 42},
        ],
    )
    state = {
        "bundles": [bundle],
        "html_text": HTML,
        "write_plan": {"action": "write", "statements": ["income"]},
    }
    out = make_persist_node(service)(state)
    assert out["status"] == "saved"
    assert service.html == HTML
    assert service.written.concepts[0]["value"] == -1_234_000
    assert service.written.concepts[1]["value"] is None
    assert len(out["sec_sign_verification"]["withheld"]) == 1
    # SH-3 (D-79): the share withheld is reported (1 withheld of 2 checked)
    assert out["sec_sign_verification"]["withheld_ratio"] == 0.5


def test_sh3_persist_logs_error_when_most_values_are_withheld(caplog, strict_gate):
    class Service:
        def persist_statement_bundle(self, bundle, **kwargs):
            return True

    bundle = SimpleNamespace(
        statement_type="income",
        values=[],
        comparative_periods=[],
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "f1",
                "context_id": "current",
                "value": 1_234_000,
            },
            {"concept": "us-gaap:MissingA", "value": 1},
            {"concept": "us-gaap:MissingB", "value": 2},
        ],
    )
    state = {
        "bundles": [bundle],
        "html_text": HTML,
        "write_plan": {"action": "write", "statements": ["income"]},
    }
    with caplog.at_level("WARNING"):
        out = make_persist_node(Service())(state)
    assert out["status"] == "saved"
    sv = out["sec_sign_verification"]
    assert sv["verified"] == 1 and len(sv["withheld"]) == 2
    assert sv["withheld_ratio"] == round(2 / 3, 4)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("withholding 2 of 3 values" in r.getMessage() for r in errors)


def test_persist_never_runs_replacement_hook_if_values_are_unverified(
    strict_gate,
):
    called = []
    bundle = SimpleNamespace(
        statement_type="income",
        values=[],
        comparative_periods=[],
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "f1",
                "context_id": "current",
                "value": 1_234_000,
            },
            {"concept": "us-gaap:Missing", "value": 42},
        ],
    )
    out = make_persist_node(SimpleNamespace())(
        {
            "bundles": [bundle],
            "html_text": HTML,
            "write_plan": {"action": "write", "statements": ["income"]},
            "pre_write_hook": lambda: called.append(True),
        }
    )
    assert out["status"] == "failed"
    assert not called


def test_persist_does_not_run_replacement_hook_when_verified_values_are_dropped():
    called = []
    bundle = SimpleNamespace(
        statement_type="income",
        values=[],
        comparative_periods=[],
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "f1",
                "context_id": "current",
                "value": 1_234_000,
            }
        ],
    )
    out = make_persist_node(SimpleNamespace())(
        {
            "bundles": [bundle],
            "html_text": HTML,
            "write_plan": {
                "action": "write",
                "statements": ["income"],
                "drop_concepts": {"income": ["us-gaap:CashFlow"]},
            },
            "pre_write_hook": lambda: called.append(True),
        }
    )
    assert out["status"] == "failed"
    assert not called


@pytest.mark.parametrize(
    "suffix",
    [
        "</body></html>\n",
        "</body>\n</html>\n</TEXT>\n</DOCUMENT>\n",
    ],
)
def test_strips_sec_cdn_akamai_tail_script_without_network(mocker, suffix):
    session = mocker.patch(
        "gotham.infrastructure.verification.sec_html_gate.requests.Session"
    )
    cdn_tag = (
        '<script type="text/javascript"  '
        'src="/InwFhQ46E/CkOtRJ2Kw/1i9bJVmfQz0mGwYQ/Qk1QICE/Xk/plNCtHahI"></script>'
    )
    doc = f"<html><body>{HTML}{cdn_tag}{suffix}"
    match = SecHtmlSignVerifier(doc).verify(
        fact_id="f1",
        context_id="current",
        concept="us-gaap:CashFlow",
        value=1_234_000,
    )
    assert match.value == -1_234_000
    session.assert_not_called()


def test_cdn_strip_remains_fail_closed_for_edgar_or_mid_body_or_non_empty_scripts(
    sec_script,
):
    # 1. Non-empty body at tail is still rejected as inline script
    bad_inline = (
        f"<html><body>{HTML}"
        '<script type="text/javascript" src="/InwFhQ46E/CkOtRJ2Kw/1i9bJVmfQz0mGwYQ/Qk1QICE/Xk/plNCtHahI">'
        "document.title='x'</script></body></html>"
    )
    with pytest.raises(SignVerificationError, match="inline scripts"):
        SecHtmlSignVerifier(bad_inline)

    # 2. /Archives/edgar/... script is NOT stripped; if it attempts a POST, fail-closed rejects it
    session = sec_script(
        b"fetch('https://www.sec.gov/InwFhQ46E', {method: 'POST'}).catch(() => {});"
    )
    edgar_script = (
        f"<html><body>{HTML}"
        '<script type="text/javascript" src="/Archives/edgar/data/320193/000032019326000020/viewer"></script>'
        "</body></html>"
    )
    with pytest.raises(SignVerificationError, match="blocked rendering"):
        SecHtmlSignVerifier(edgar_script)
    session.get.assert_called_once()


def test_html_recovered_breakdown_verified_against_rendered_table_and_fails_closed():
    untagged_html = """
    <html><body>
      <xbrli:context id="c26"><xbrli:period><xbrli:startDate>2026-03-29</xbrli:startDate><xbrli:endDate>2026-06-27</xbrli:endDate></xbrli:period></xbrli:context>
      <h2>Disaggregated Revenue (in millions)</h2>
      <table>
        <tr><th>Category</th><th>Three Months Ended June 27, 2026</th><th>Three Months Ended June 28, 2025</th></tr>
        <tr><td>Total Revenue</td>
            <td><ix:nonFraction id="rev1" name="us-gaap:Revenues" contextRef="c26" scale="6">100</ix:nonFraction></td>
            <td>90</td></tr>
        <tr><td>iPhone</td><td>60</td><td>52</td></tr>
        <tr><td>Services</td><td>40</td><td>38</td></tr>
        <tr style="display:none"><td>Hidden Ghost Segment</td><td>25</td><td>20</td></tr>
      </table>
    </body></html>
    """
    bundle = SimpleNamespace(
        statement_type="income",
        form_type="10-Q",
        reporting_period={"end_date": "2026-06-27", "fiscal_year": 2026, "quarter": 3},
        concepts=[
            {
                "concept": "us-gaap:Revenues",
                "fact_id": "rev1",
                "context_id": "c26",
                "value": 100_000_000.0,
                "dimensional_facts": [
                    # 1. Valid untagged HTML-recovered breakdown for 2026 -> VERIFIED
                    {
                        "label": "iPhone",
                        "value": 60_000_000.0,
                        "source": "html_breakdown_agent",
                    },
                    # 2. Prior-year 2025 column value (52M) claimed for 2026 -> WITHHELD
                    {
                        "label": "iPhone",
                        "value": 52_000_000.0,
                        "source": "html_breakdown_agent",
                    },
                    # 3. CSS display:none row -> WITHHELD
                    {
                        "label": "Hidden Ghost Segment",
                        "value": 25_000_000.0,
                        "source": "html_breakdown_agent",
                    },
                    # 4. Hallucinated value -> WITHHELD
                    {
                        "label": "Services",
                        "value": 99_000_000.0,
                        "source": "html_breakdown_agent",
                    },
                ],
            }
        ],
        comparative_periods=[],
        values=[],
    )
    verifier = SecHtmlSignVerifier(untagged_html)
    res = verify_statement_bundle(bundle, verifier)

    assert res["verified"] == 2  # rev1 + iPhone (60M)
    assert len(res["withheld"]) == 3  # 52M wrong-year, 25M hidden, 99M hallucinated
    kept_dims = bundle.concepts[0]["dimensional_facts"]
    assert len(kept_dims) == 1
    assert kept_dims[0]["label"] == "iPhone"
    assert kept_dims[0]["value"] == 60_000_000.0
    assert kept_dims[0]["sec_html_sign"]["fact_id"].startswith("html-cell:")


@pytest.mark.parametrize(
    "quarter, start, end, accepted",
    [
        (2, "2025-09-28", "2026-03-28", True),  # six months
        (3, "2025-09-28", "2026-06-27", True),  # nine months
        (2, "2025-09-28", "2026-06-27", False),  # wrong length for Q2
        (1, "2025-09-28", "2026-03-28", False),  # Q1 is never year-to-date
    ],
)
def test_year_to_date_cash_flow_is_verified_for_its_own_quarter(
    quarter, start, end, accepted
):
    html = (
        f'<xbrli:context id="ytd"><xbrli:period><xbrli:startDate>{start}'
        f"</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period>"
        "</xbrli:context><table><tr><td>Operating cash flow</td><td><ix:nonFraction "
        'id="y1" name="us-gaap:CashFlow" contextRef="ytd" scale="3">1,234'
        "</ix:nonFraction></td></tr></table>"
    )
    bundle = SimpleNamespace(
        statement_type="cashflow",
        form_type="10-Q",
        reporting_period={"end_date": end, "quarter": quarter},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "y1",
                "context_id": "ytd",
                "value": 1_234_000.0,
            }
        ],
        comparative_periods=[],
        values=[],
    )

    result = verify_statement_bundle(bundle, SecHtmlSignVerifier(html))

    assert result["verified"] == int(accepted)


def test_dash_tagged_as_zero_is_zero():
    html = HTML.replace(
        'scale="3">1,234</ix:nonFraction></td>\n  </tr>',
        'scale="3" format="ixt:fixed-zero">\u2014</ix:nonFraction></td>\n  </tr>',
    )
    assert html != HTML

    match = SecHtmlSignVerifier(html).verify(
        fact_id="f2", context_id="prior", concept="us-gaap:CashFlow", value=0
    )

    assert match.value == 0


def _q3_cash_flow_replace_state(called, **extra):
    html = (
        '<xbrli:context id="ytd"><xbrli:period><xbrli:startDate>2025-09-28'
        "</xbrli:startDate><xbrli:endDate>2026-06-27</xbrli:endDate></xbrli:period>"
        "</xbrli:context><table><tr><td>Operating cash flow</td><td><ix:nonFraction "
        'id="y1" name="us-gaap:CashFlow" contextRef="ytd" scale="3">1,234'
        "</ix:nonFraction></td></tr></table>"
    )
    bundle = SimpleNamespace(
        statement_type="cashflow",
        form_type="10-Q",
        reporting_period={"end_date": "2026-06-27", "fiscal_year": 2026, "quarter": 3},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": "y1",
                "context_id": "ytd",
                "value": 1_234_000.0,
            }
        ],
        comparative_periods=[],
        values=[],
    )
    return {
        "bundles": [bundle],
        "html_text": html,
        "write_plan": {"action": "write", "statements": ["cashflow"]},
        "pre_write_hook": lambda: called.append(True),
        **extra,
    }


class _Writer:
    def persist_statement_bundle(self, bundle, **kwargs):
        return True


def test_q3_cash_flow_replace_is_refused_when_earlier_quarters_may_go():
    called = []
    out = make_persist_node(_Writer())(_q3_cash_flow_replace_state(called))
    assert out["status"] == "failed"
    assert "pre-write replacement" in out["error"]
    assert not called


def test_q3_cash_flow_replace_runs_when_earlier_quarters_are_kept():
    # PLTR 10-Q Q3: the delete is scoped to Q3 and Q1/Q2 cash flow is stored,
    # so the quarter is still derived from the nine-month total
    called = []
    out = make_persist_node(_Writer())(
        _q3_cash_flow_replace_state(called, year_to_date_inputs_kept=True)
    )
    assert out["status"] == "saved"
    assert called == [True]


def test_a_verified_value_says_whether_it_is_printed_reversed():
    """D-218: kept when the gate runs again on the value it already signed."""

    def verified(fact_id, context, value, year):
        item = {
            "concept": "us-gaap:CashFlow",
            "value": value,
            "fact_id": fact_id,
            "context_id": context,
        }
        bundle = SimpleNamespace(
            statement_type="cashflow",
            form_type="10-K",
            reporting_period={"end_date": f"{year}-12-31", "fiscal_year": year},
            values=[],
            concepts=[item],
            dimensional_facts=[],
            comparative_periods=[],
        )
        for _ in range(2):
            verify_statement_bundle(bundle, SecHtmlSignVerifier(HTML))
        return item["value"], item["sec_html_sign"]["reversed"]

    assert verified("f1", "current", 1_234_000.0, 2024) == (-1_234_000.0, True)
    assert verified("f2", "prior", 1_234_000.0, 2023) == (1_234_000.0, False)
