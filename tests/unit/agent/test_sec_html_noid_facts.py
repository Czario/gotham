"""D-169: inline facts without an ``id`` are found by concept and context.

PLTR's FY2021 Q2 10-Q tags 780 values inline but gives only 38 an id (the
standard needs one only on a fact something points to); the gate matched by
id alone, so most values were withheld and the filing was not saved.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from gotham.infrastructure.verification.sec_html_gate import (
    SecHtmlSignVerifier,
    SignVerificationError,
    give_ids_to_unidentified_facts,
    verify_statement_bundle,
)

CONTEXTS = """
<xbrli:context id="current"><xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:context id="prior"><xbrli:period><xbrli:startDate>2023-01-01</xbrli:startDate><xbrli:endDate>2023-12-31</xbrli:endDate></xbrli:period></xbrli:context>
"""

NOID = (
    CONTEXTS
    + """
<table>
  <tr><td>Operating cash flow</td>
    <td>(<ix:nonFraction name="us-gaap:CashFlow" contextRef="current"
        scale="3">1,234</ix:nonFraction>)</td>
    <td><ix:nonFraction name="us-gaap:CashFlow" contextRef="prior"
        scale="3">1,000</ix:nonFraction></td>
  </tr>
</table>
"""
)


def test_generated_ids_keep_existing_ones_and_number_the_rest():
    html = (
        '<ix:nonFraction id="keep" name="a">1</ix:nonFraction>'
        '<IX:NONFRACTION name="b">2</IX:NONFRACTION>'
        '<ix:nonFraction name="c">3</ix:nonFraction>'
    )
    out = give_ids_to_unidentified_facts(html)
    assert re.findall(r'id="([^"]+)"', out) == [
        "keep",
        "gotham-noid-1",
        "gotham-noid-2",
    ]
    assert give_ids_to_unidentified_facts(html) == out  # stable


def test_a_fact_without_id_verifies_by_concept_and_context():
    match = SecHtmlSignVerifier(NOID).verify_by_identity(
        context_id="current", concept="us-gaap:CashFlow", value=1_234_000
    )
    assert match.value == -1_234_000  # the cell's parentheses still decide
    assert match.fact_id.startswith("gotham-noid-")


@pytest.mark.parametrize(
    ("context", "concept", "value"),
    [
        ("current", "us-gaap:CashFlow", 1_000),  # wrong magnitude
        ("prior", "us-gaap:CashFlow", 1_234_000),  # other period's cell
        ("current", "us-gaap:Other", 1_234_000),  # no such fact
    ],
)
def test_the_same_checks_reject_a_wrong_value_period_or_concept(
    context, concept, value
):
    with pytest.raises(SignVerificationError):
        SecHtmlSignVerifier(NOID).verify_by_identity(
            context_id=context, concept=concept, value=value
        )


def _repeated(second_cell: str) -> str:
    return (
        CONTEXTS
        + f"""
<table><tr><td>Revenue</td>
  <td><ix:nonFraction name="us-gaap:Revenues" contextRef="current" scale="3">500</ix:nonFraction></td>
</tr></table>
<table><tr><td>Revenue (note)</td><td>{second_cell}</td></tr></table>
"""
    )


def test_a_fact_repeated_in_a_note_verifies_when_both_agree():
    html = _repeated(
        '<ix:nonFraction name="us-gaap:Revenues" contextRef="current" scale="3">500</ix:nonFraction>'
    )
    match = SecHtmlSignVerifier(html).verify_by_identity(
        context_id="current", concept="us-gaap:Revenues", value=500_000
    )
    assert match.value == 500_000


def test_a_repeated_fact_shown_with_opposite_signs_is_rejected():
    html = _repeated(
        '(<ix:nonFraction name="us-gaap:Revenues" contextRef="current" scale="3">500</ix:nonFraction>)'
    )
    with pytest.raises(SignVerificationError, match="different signs"):
        SecHtmlSignVerifier(html).verify_by_identity(
            context_id="current", concept="us-gaap:Revenues", value=500_000
        )


def test_bundle_verifies_items_without_fact_id_and_records_how():
    bundle = SimpleNamespace(
        statement_type="income",
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31"},
        concepts=[
            {
                "concept": "us-gaap:CashFlow",
                "fact_id": None,
                "context_id": "current",
                "value": 1_234_000,
                "dimensional_facts": [],
            }
        ],
        comparative_periods=[],
        values=[],
    )
    result = verify_statement_bundle(bundle, SecHtmlSignVerifier(NOID))
    assert result["verified"] == 1 and result["unmatched"] == []
    item = bundle.concepts[0]
    assert item["value"] == -1_234_000
    assert item["sec_html_sign"]["matched_by"] == "concept_context"
