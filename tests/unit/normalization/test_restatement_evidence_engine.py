"""Unit tests for the evidence-based Restatement & Comparative Revision Engine."""

from __future__ import annotations

from data_normalization_service.services.restatement_evidence_engine import (
    COMPARATIVE_CHANGE_UNCONFIRMED,
    CONFIRMED,
    EVIDENCE_8K_ITEM_4_02,
    EVIDENCE_ADJUSTMENT_TABLE,
    EVIDENCE_AMENDMENT,
    EVIDENCE_COVER_PAGE,
    EVIDENCE_FOOTNOTE_DISCLOSURE,
    EVIDENCE_NONE,
    FORMAL_RESTATEMENT,
    NO_CHANGE,
    PRIOR_PERIOD_ERROR_REVISION,
    PROBABLE,
    RECLASSIFICATION,
    UNVERIFIED,
    check_original_html_stale_extraction,
    classify_revision,
    extract_item_402_filings,
)


def test_no_change_returns_confirmed_no_change():
    ev = classify_revision(original_value=8_449_000_000.0, latest_value=8_449_000_000.0)
    assert ev.revision_type == NO_CHANGE
    assert ev.verification_status == CONFIRMED
    assert ev.evidence_type == EVIDENCE_NONE


def test_form_8k_item_402_confirms_formal_restatement():
    filings = [
        {
            "form": "8-K",
            "accessionNumber": "0001-25-000010",
            "filingDate": "2025-03-15",
            "items": ["2.02", "9.01"],
        },
        {
            "form": "8-K",
            "accessionNumber": "0001-25-000022",
            "filingDate": "2025-04-02",
            "items": ["4.02", "9.01"],
        },
    ]
    item_402 = extract_item_402_filings(filings)
    assert len(item_402) == 1
    assert item_402[0]["accession_number"] == "0001-25-000022"

    ev = classify_revision(
        original_value=7_530_000_000.0,
        latest_value=8_449_000_000.0,
        original_filing_date="2025-02-05",
        revising_form_type="10-K/A",
        revising_accession="0001-25-000030",
        revising_filing_date="2025-04-15",
        item_402_filings=item_402,
        visible_lines=[
            "Previously issued financial statements should no longer be relied upon due to an accounting error."
        ],
    )
    assert ev.revision_type == FORMAL_RESTATEMENT
    assert ev.verification_status == CONFIRMED
    assert ev.evidence_type == EVIDENCE_8K_ITEM_4_02
    assert ev.evidence_accession == "0001-25-000022"
    assert "no longer be relied upon" in (ev.evidence_text or "")


def test_amendment_with_explanatory_note_confirms_formal_restatement():
    ev = classify_revision(
        original_value=100_000_000.0,
        latest_value=92_000_000.0,
        revising_form_type="10-K/A",
        revising_accession="0001-25-000099",
        revising_filing_date="2025-05-01",
        visible_lines=[
            "Note 2: Restatement of previously issued financial statements to correct revenue recognition."
        ],
    )
    assert ev.revision_type == FORMAL_RESTATEMENT
    assert ev.verification_status == CONFIRMED
    assert ev.evidence_type == EVIDENCE_AMENDMENT


def test_little_r_adjustment_table_confirms_prior_period_error_revision():
    ev = classify_revision(
        original_value=7_530_000_000.0,
        latest_value=8_449_000_000.0,
        revising_form_type="10-Q",
        revising_accession="0001-26-000048",
        revising_filing_date="2026-04-30",
        visible_lines=[
            "Note 1: Immaterial correction of an error in prior period liabilities."
        ],
        rendered_tables=[
            {
                "title": "Revision of Prior Period Financial Statements (in millions)",
                "rows": [
                    ["Line Item", "As Previously Reported", "Adjustment", "As Revised"],
                    ["Other long-term liabilities", "7,530", "919", "8,449"],
                ],
            }
        ],
    )
    assert ev.revision_type == PRIOR_PERIOD_ERROR_REVISION
    assert ev.verification_status == CONFIRMED
    assert ev.evidence_type == EVIDENCE_ADJUSTMENT_TABLE
    assert "7,530" in (ev.evidence_text or "") and "8,449" in (ev.evidence_text or "")


def test_reclassification_disclosure_classified_as_reclassification_not_restatement():
    ev = classify_revision(
        original_value=133_312_000.0,
        latest_value=149_556_000.0,
        revising_form_type="10-Q",
        revising_accession="0001321655-23-000090",
        revising_filing_date="2023-08-07",
        visible_lines=[
            "Note 2. Summary of Significant Accounting Policies",
            "Certain prior period amounts have been reclassified to conform to the current period presentation.",
        ],
    )
    assert ev.revision_type == RECLASSIFICATION
    assert ev.verification_status == PROBABLE
    assert ev.evidence_type == EVIDENCE_FOOTNOTE_DISCLOSURE
    assert "reclassified" in (ev.evidence_text or "").lower()


def test_cover_page_error_checkbox_returns_probable_revision():
    ev = classify_revision(
        original_value=50_000_000.0,
        latest_value=48_000_000.0,
        revising_form_type="10-K",
        revising_accession="0001-26-000011",
        revising_filing_date="2026-02-20",
        visible_lines=[
            "Indicate by check mark whether the financial statements reflect the correction of an error to previously issued financial statements. ☑",
        ],
    )
    assert ev.revision_type == PRIOR_PERIOD_ERROR_REVISION
    assert ev.verification_status == PROBABLE
    assert ev.evidence_type == EVIDENCE_COVER_PAGE


def test_unexplained_comparative_difference_never_labeled_restatement():
    ev = classify_revision(
        original_value=7_530_000_000.0,
        latest_value=8_449_000_000.0,
        revising_form_type="10-Q",
        revising_accession="0001652044-26-000048",
        revising_filing_date="2026-04-30",
        visible_lines=["Condensed Consolidated Balance Sheets (unaudited)"],
    )
    assert ev.revision_type == COMPARATIVE_CHANGE_UNCONFIRMED
    assert ev.verification_status == UNVERIFIED
    assert ev.evidence_type == EVIDENCE_NONE
    assert ev.evidence_text is None


def test_8k_item_402_body_verified_for_matching_year_and_extracts_quote():
    filings = [
        {
            "form": "8-K",
            "accessionNumber": "0001-25-000022",
            "filingDate": "2025-04-02",
            "primaryDocument": "form8k.htm",
            "items": ["4.02"],
        }
    ]
    item_402 = extract_item_402_filings(filings)
    assert item_402[0]["primary_document"] == "form8k.htm"

    html_8k = (
        "<html><body><p>Item 4.02 Non-Reliance on Previously Issued Financial Statements.</p>"
        "<p>On March 31, 2025, the Audit Committee concluded that the FY2024 financial statements "
        "for the year ended December 31, 2024 should no longer be relied upon due to an accounting error.</p>"
        "</body></html>"
    )
    ev = classify_revision(
        original_value=100_000_000.0,
        latest_value=90_000_000.0,
        original_filing_date="2025-02-15",
        revising_form_type="10-K/A",
        revising_accession="0001-25-000030",
        revising_filing_date="2025-04-15",
        item_402_filings=item_402,
        company_cik="0001234567",
        fiscal_year=2024,
        period_end="2024-12-31",
        sec_html_fetcher=lambda cik, acc, doc: html_8k,
    )
    assert ev.revision_type == FORMAL_RESTATEMENT
    assert ev.verification_status == CONFIRMED
    assert ev.evidence_type == EVIDENCE_8K_ITEM_4_02
    assert "2024" in (ev.evidence_text or "")
    assert "should no longer be relied upon" in (ev.evidence_text or "")


def test_8k_item_402_for_different_fiscal_year_does_not_overmatch():
    item_402 = [
        {
            "accession_number": "0001-25-000022",
            "filing_date": "2025-04-02",
            "form_type": "8-K",
            "primary_document": "form8k.htm",
        }
    ]
    # 8-K only covers FY2021, not FY2024
    html_8k = (
        "<html><body><p>Item 4.02 Non-Reliance on Previously Issued Financial Statements.</p>"
        "<p>The financial statements for fiscal year 2021 should no longer be relied upon.</p>"
        "</body></html>"
    )
    ev = classify_revision(
        original_value=100_000_000.0,
        latest_value=90_000_000.0,
        original_filing_date="2025-02-15",
        revising_form_type="10-Q",
        revising_accession="0001-25-000048",
        revising_filing_date="2025-05-01",
        item_402_filings=item_402,
        company_cik="0001234567",
        fiscal_year=2024,
        period_end="2024-12-31",
        visible_lines=["Condensed Consolidated Balance Sheets"],
        sec_html_fetcher=lambda cik, acc, doc: html_8k,
    )
    assert ev.revision_type == COMPARATIVE_CHANGE_UNCONFIRMED
    assert ev.verification_status == UNVERIFIED


def test_original_html_stale_extraction_detects_googl_bug_and_rejects_real_change():
    googl_10k_html = (
        "<html><body><table>"
        "<tr><td>Other long-term liabilities</td><td>$ 7,123</td><td>$ 8,449</td></tr>"
        "</table></body></html>"
    )
    # Stored legacy value 7,530M is NOT in original 10-K; incoming 8,449M IS -> stale bug!
    assert (
        check_original_html_stale_extraction(
            googl_10k_html,
            stored_original_value=7_530_000_000.0,
            incoming_value=8_449_000_000.0,
            concept="us-gaap:OtherLiabilitiesNoncurrent",
            label="Other long-term liabilities",
        )
        is True
    )

    # If original 10-K actually reported 7,123M -> NOT a stale bug (real comparative change)
    assert (
        check_original_html_stale_extraction(
            googl_10k_html,
            stored_original_value=7_123_000_000.0,
            incoming_value=8_449_000_000.0,
            concept="us-gaap:OtherLiabilitiesNoncurrent",
            label="Other long-term liabilities",
        )
        is False
    )


def test_llm_verification_confirms_line_item_and_skips_when_exact_table_matched():
    class _FakeLlm:
        def __init__(self, reply: str):
            self.reply = reply
            self.calls = 0

        def invoke(self, prompt: str) -> str:
            self.calls += 1
            return self.reply

    # 1. LLM upgrades generic reclassification note when it confirms line-item attribution
    llm_confirm = _FakeLlm(
        '{"revision_type": "RECLASSIFICATION", "verification_status": "CONFIRMED", '
        '"evidence_text": "Prepaid expenses and other current assets were reclassified to conform to current presentation."}'
    )
    ev = classify_revision(
        original_value=133_312_000.0,
        latest_value=149_556_000.0,
        revising_form_type="10-Q",
        revising_accession="0001321655-23-000090",
        revising_filing_date="2023-08-08",
        concept="us-gaap:PrepaidExpenseAndOtherAssetsCurrent",
        label="Prepaid expenses and other current assets",
        period_end="2022-12-31",
        visible_lines=[
            "Note 2: Prepaid expenses and other current assets were reclassified to conform to current presentation."
        ],
        enable_llm=True,
        llm_client=llm_confirm,
    )
    assert llm_confirm.calls == 1
    assert ev.revision_type == RECLASSIFICATION
    assert ev.verification_status == CONFIRMED
    assert ev.llm_verified is True

    # 2. LLM downgrades unrelated boilerplate to COMPARATIVE_CHANGE_UNCONFIRMED
    llm_reject = _FakeLlm(
        '{"revision_type": "COMPARATIVE_CHANGE_UNCONFIRMED", "verification_status": "UNVERIFIED", "evidence_text": null}'
    )
    ev2 = classify_revision(
        original_value=133_312_000.0,
        latest_value=149_556_000.0,
        revising_form_type="10-Q",
        revising_accession="0001321655-23-000090",
        revising_filing_date="2023-08-08",
        concept="us-gaap:OtherAssetsNoncurrent",
        label="Other non-current assets",
        visible_lines=[
            "Certain prior period amounts in cash flows have been reclassified to conform to the current period presentation."
        ],
        enable_llm=True,
        llm_client=llm_reject,
    )
    assert llm_reject.calls == 1
    assert ev2.revision_type == COMPARATIVE_CHANGE_UNCONFIRMED
    assert ev2.verification_status == UNVERIFIED
    assert ev2.evidence_text is None

    # 3. Exact adjustment table already matched -> LLM must NOT be called
    llm_should_not_run = _FakeLlm("{}")
    ev3 = classify_revision(
        original_value=7_530_000_000.0,
        latest_value=8_449_000_000.0,
        revising_form_type="10-Q",
        rendered_tables=[
            {
                "title": "Revision of Prior Period Financial Statements",
                "rows": [
                    ["Line Item", "As Previously Reported", "Adjustment", "As Revised"],
                    ["Other long-term liabilities", "7,530", "919", "8,449"],
                ],
            }
        ],
        visible_lines=[
            "Immaterial correction of an error in prior period liabilities."
        ],
        enable_llm=True,
        llm_client=llm_should_not_run,
    )
    assert llm_should_not_run.calls == 0
    assert ev3.revision_type == PRIOR_PERIOD_ERROR_REVISION
    assert ev3.verification_status == CONFIRMED


def test_extract_item_402_from_raw_sec_submissions_recent_dict():
    raw_company_data = {
        "cik": "0001234567",
        "filings": {
            "recent": {
                "form": ["10-K", "8-K", "8-K/A"],
                "accessionNumber": [
                    "0001-25-000001",
                    "0001-25-000002",
                    "0001-25-000003",
                ],
                "filingDate": ["2025-02-10", "2025-03-01", "2025-03-05"],
                "items": [[], ["2.02", "9.01"], ["4.02", "9.01"]],
                "primaryDocument": ["k10.htm", "k8_earn.htm", "k8a_402.htm"],
            }
        },
    }
    found = extract_item_402_filings(raw_company_data)
    assert len(found) == 1
    assert found[0]["accession_number"] == "0001-25-000003"
    assert found[0]["form_type"] == "8-K/A"
    assert found[0]["primary_document"] == "k8a_402.htm"
