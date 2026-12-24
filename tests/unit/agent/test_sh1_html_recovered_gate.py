"""SH-1 (D3, D-133): the gate path for values with no iXBRL fact id.

Before: a self-declared ``source`` chose a weaker path (fuzzy label, guessed
scale, first match wins, year checked only when the header had one, sign of a
cost taken from the input). After: every value with no ``fact_id`` goes the
same way whatever its ``source`` says, and is verified only when

* exactly one visible cell matches (an exact label beats a fuzzy one),
* that cell's column header names the reporting period's year,
* the scale is the one the table or document declares (no guessing),
* the sign is the one the cell shows, and
* no other claim already used that cell.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gotham.infrastructure.verification.sec_html_gate import (
    SecHtmlSignVerifier,
    SignVerificationError,
    verify_statement_bundle,
)

PERIOD = {"end_date": "2026-06-27", "fiscal_year": 2026, "quarter": 3}


def _html(body: str, title: str = "Revenue (in millions)") -> str:
    return f"<html><body><h2>{title}</h2>{body}</body></html>"


TABLE = _html(
    """
    <table>
      <tr><th>Category</th><th>June 27, 2026</th><th>June 28, 2025</th></tr>
      <tr><td>iPhone</td><td>60</td><td>52</td></tr>
      <tr><td>Services</td><td>40</td><td>38</td></tr>
      <tr><td>Cost of sales</td><td>25</td><td>(7)</td></tr>
    </table>
    """
)


def _verify(html: str, **kw):
    return SecHtmlSignVerifier(html).verify_rendered_table_cell(
        reporting_period=PERIOD, **kw
    )


def test_verifies_a_unique_cell_in_the_period_column():
    got = _verify(TABLE, label="iPhone", value=60_000_000.0)
    assert got.value == 60_000_000.0
    assert got.fact_id.startswith("html-cell:")


def test_rejects_the_same_value_in_two_cells():
    html = _html(
        """
        <table>
          <tr><th>Segment</th><th>2026</th><th>2025</th></tr>
          <tr><td>Services</td><td>40</td><td>38</td></tr>
        <tr><td>Other</td><td>1</td><td>1</td></tr>
        </table>
        <table>
          <tr><th>Region</th><th>2026</th><th>2025</th></tr>
          <tr><td>Services</td><td>40</td><td>35</td></tr>
        <tr><td>Other</td><td>1</td><td>1</td></tr>
        </table>
        """
    )
    with pytest.raises(SignVerificationError, match="unique"):
        _verify(html, label="Services", value=40_000_000.0)


def test_exact_label_wins_over_a_fuzzy_one():
    html = _html(
        """
        <table>
          <tr><th>Category</th><th>2026</th></tr>
          <tr><td>Services</td><td>40</td></tr>
          <tr><td>Services and other</td><td>40</td></tr>
        </table>
        """
    )
    got = _verify(html, label="Services", value=40_000_000.0)
    assert got.fact_id.endswith(":1:1")


def test_rejects_a_column_with_no_period_header():
    html = _html(
        """
        <table>
          <tr><th>Category</th><th>Current</th><th>Prior</th></tr>
          <tr><td>iPhone</td><td>60</td><td>52</td></tr>
        <tr><td>Other</td><td>1</td><td>1</td></tr>
        </table>
        """
    )
    with pytest.raises(SignVerificationError):
        _verify(html, label="iPhone", value=60_000_000.0)


def test_rejects_when_the_reporting_period_is_unknown():
    verifier = SecHtmlSignVerifier(TABLE)
    with pytest.raises(SignVerificationError):
        verifier.verify_rendered_table_cell(label="iPhone", value=60_000_000.0)


def test_does_not_guess_the_scale():
    html = _html(
        """
        <table>
          <tr><th>Category</th><th>2026</th></tr>
          <tr><td>iPhone</td><td>60</td></tr>
        <tr><td>Other</td><td>1</td></tr>
        </table>
        """,
        title="Revenue",
    )
    with pytest.raises(SignVerificationError):
        _verify(html, label="iPhone", value=60_000_000.0)
    # with no declared scale the cell is read as written
    assert _verify(html, label="iPhone", value=60.0).value == 60.0


def test_declared_scale_is_the_only_scale():
    with pytest.raises(SignVerificationError):
        _verify(TABLE, label="iPhone", value=60.0)


def test_sign_comes_from_the_cell_not_the_input():
    got = _verify(
        TABLE, label="Cost of sales", value=-25_000_000.0, concept="CostOfRevenue"
    )
    assert got.value == 25_000_000.0


def test_a_cell_verifies_only_one_claim():
    verifier = SecHtmlSignVerifier(TABLE)
    first = verifier.verify_rendered_table_cell(
        label="iPhone", value=60_000_000.0, concept="x:A", reporting_period=PERIOD
    )
    # the same claim again (a retry) is fine
    again = verifier.verify_rendered_table_cell(
        label="iPhone", value=60_000_000.0, concept="x:A", reporting_period=PERIOD
    )
    assert again.fact_id == first.fact_id
    with pytest.raises(SignVerificationError, match="already"):
        verifier.verify_rendered_table_cell(
            label="iPhone", value=60_000_000.0, concept="x:B", reporting_period=PERIOD
        )


def _bundle(facts):
    return SimpleNamespace(
        statement_type="income",
        form_type="10-Q",
        reporting_period=PERIOD,
        concepts=[{"concept": "us-gaap:Revenues", "dimensional_facts": facts}],
        comparative_periods=[],
        values=[],
    )


@pytest.mark.parametrize(
    "source", ["html_breakdown_agent", "", "xbrl", "anything_else"]
)
def test_source_label_does_not_choose_the_path(source):
    good = {"label": "iPhone", "value": 60_000_000.0, "source": source}
    bad = {"label": "Services", "value": 99_000_000.0, "source": source}
    bundle = _bundle([good, bad])
    res = verify_statement_bundle(bundle, SecHtmlSignVerifier(TABLE))
    kept = bundle.concepts[0]["dimensional_facts"]
    assert [f["label"] for f in kept if "sec_html_sign" in f] == ["iPhone"]
    assert len(res["unmatched"]) == 1


# ── a page without inline tags prints the sign (D-318) ──────────────────────

UNTAGGED = _html(
    """
    <table>
      <tr><td></td><td>2016</td><td>2015</td></tr>
      <tr><td>Net income</td><td>614</td><td>631</td></tr>
      <tr><td>Stock-based compensation expense</td><td>204</td><td>158</td></tr>
      <tr><td>Inventories</td><td>66</td><td>(95)</td></tr>
      <tr><td>Accounts payable</td><td>(11)</td><td>(27)</td></tr>
      <tr><td>Other long-term liabilities</td><td>(97)</td><td>(41)</td></tr>
    </table>
    <table>
      <tr><td></td><td>2016</td><td>2015</td></tr>
      <tr><td>Segment income</td><td>951</td><td>900</td></tr>
      <tr><td>Stock-based compensation</td><td>(204)</td><td>(158)</td></tr>
    </table>
    """,
    title="Cash flows (in millions)",
)


def _untagged(html, **changed):
    lines = {
        "Net income": (614, ""),
        "Stock-based compensation": (204, ""),
        "Inventories": (-66, "negatedLabel"),
        "Accounts payable": (-11, ""),
        "Other long-term liabilities": (-97, "negatedLabel"),
        **changed,
    }
    bundle = SimpleNamespace(
        statement_type="cashflow",
        form_type="10-K",
        reporting_period={"end_date": "2016-01-31", "fiscal_year": 2016},
        concepts=[
            {
                "concept": f"x:{label}",
                "label": label,
                "value": value * 1e6,
                "fact_id": f"Fact-{label}",
                "context_id": "c",
                "preferred_label_role": role,
            }
            for label, (value, role) in lines.items()
        ],
    )
    verify_statement_bundle(bundle, SecHtmlSignVerifier(html))
    return {c["label"]: c for c in bundle.concepts}


def test_the_page_decides_over_a_wrong_negated_label():
    got = _untagged(UNTAGGED)
    assert {k: v["value"] / 1e6 for k, v in got.items()} == {
        "Net income": 614,
        # the note deducts it, the statement adds it
        "Stock-based compensation": 204,
        "Inventories": 66,
        "Accounts payable": -11,
        "Other long-term liabilities": -97,
    }
    signs = {k: v["sign_info"] for k, v in got.items()}
    assert signs["Inventories"] == {"sign_from": "filing_page", "reversed": True}
    assert signs["Other long-term liabilities"]["reversed"] is False


def test_a_figure_the_page_does_not_print_keeps_the_sign_of_its_label():
    got = _untagged(UNTAGGED, Other=(5, "negatedLabel"))["Other"]
    assert got["value"] == -5e6
    assert got["sign_info"]["sign_from"] == "xbrl_negated_label"


def test_two_lines_with_one_label_and_amount_take_the_sign_of_their_labels():
    """D-332: the investing line is printed as "Investment in non-affiliates (5)"."""
    html = UNTAGGED.replace(
        "<tr><td>Inventories",
        "<tr><td>Other</td><td>5</td><td>(4)</td></tr><tr><td>Inventories",
        1,
    )
    assert html != UNTAGGED

    def other(concept, value):
        return {
            "concept": concept,
            "label": "Other",
            "value": value * 1e6,
            "fact_id": concept,
            "context_id": "c",
            "preferred_label_role": "negatedLabel",
        }

    def signs(*others):
        bundle = SimpleNamespace(
            statement_type="cashflow",
            form_type="10-K",
            reporting_period={"end_date": "2016-01-31", "fiscal_year": 2016},
            concepts=[*_untagged(UNTAGGED).values(), *others],
        )
        for item in bundle.concepts[: -len(others)]:
            item.pop("sign_info")
        verify_statement_bundle(bundle, SecHtmlSignVerifier(html))
        return [o["value"] / 1e6 for o in others]

    assert signs(other("x:Operating", -5), other("x:Investing", 5)) == [5, -5]
    assert signs(other("x:Operating", -5), other("x:Investing", 7)) == [5, -7]


def test_a_second_check_does_not_turn_the_sign_again():
    from gotham.domain.statements.sign_convention import is_reversed

    item = _untagged(UNTAGGED)["Inventories"]
    bundle = SimpleNamespace(
        statement_type="cashflow",
        form_type="10-K",
        reporting_period={"end_date": "2016-01-31", "fiscal_year": 2016},
        concepts=[item],
    )
    verify_statement_bundle(bundle, SecHtmlSignVerifier(UNTAGGED))
    assert item["value"] == 66e6 and is_reversed(item) is True
