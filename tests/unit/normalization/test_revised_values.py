"""Unit tests for Original (As-Reported) vs. Revised values design & backfill."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from bson import ObjectId

from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from gotham.domain.statements.models import (
    Filing,
    FinancialStatement,
    StatementBundle,
)
from gotham.application.normalization.comparative import (
    extract_comparative_period_slices,
)
from gotham.application.normalization.service import (
    FinancialNormalizationService,
)
from gotham.application.normalization.revisions.backfill import (
    backfill_revised_values_for_company,
    expand_forms_with_amendments,
)
from gotham.application.normalization.revisions.revision_tracker import (
    is_within_rounding_tolerance,
    merge_value_observation,
)
from gotham.domain.filings.validation.revisions import (
    filter_valid_comparative_slices,
)


def test_chronological_comparative_revision_preserves_as_reported_and_revisions():
    # Step 1: Original FY2025 10-K
    res1 = merge_value_observation(
        None,
        value=394_328_000_000.0,
        form_type="10-K",
        accession_number="0000320193-25-000079",
        filing_date="2025-11-01",
        decimals="-6",
        fact_id="f-orig",
    )
    assert res1["action"] == "insert"
    assert res1["value"] == 394_328_000_000.0
    assert res1["is_revised"] is False
    assert res1["as_reported"]["value"] == 394_328_000_000.0
    assert res1["as_reported"]["accession_number"] == "0000320193-25-000079"

    stored_doc = {
        "_id": ObjectId(),
        "value": res1["value"],
        "accession_number": "0000320193-25-000079",
        "form_type": "10-K",
        "filing_date": "2025-11-01",
        "as_reported": res1["as_reported"],
        "is_revised": res1["is_revised"],
        "revisions": res1["revisions"],
    }

    # Step 2: FY2026 10-K comparative column revises FY2025 Revenue
    res2 = merge_value_observation(
        stored_doc,
        value=391_035_000_000.0,
        form_type="10-K",
        accession_number="0000320193-26-000050",
        filing_date="2026-10-30",
        decimals="-6",
        fact_id="f-comp",
        is_comparative=True,
    )
    assert res2["action"] == "update"
    assert res2["value"] == 391_035_000_000.0
    assert res2["is_revised"] is True
    # Original value remains permanently frozen in as_reported!
    assert res2["as_reported"]["value"] == 394_328_000_000.0
    assert res2["as_reported"]["accession_number"] == "0000320193-25-000079"
    assert res2["revised_info"]["previous_value"] == 394_328_000_000.0
    assert res2["revised_info"]["delta"] == -3_293_000_000.0
    assert res2["revised_info"]["revision_source"] == "comparative_period"
    assert len(res2["revisions"]) == 2
    assert [r["role"] for r in res2["revisions"]] == [
        "original_primary",
        "comparative_revision",
    ]


def test_out_of_order_backfill_older_filing_does_not_overwrite_newer_revised():
    # Suppose FY2026 10-K comparative figure (391,035M) is already in DB
    existing_doc = {
        "_id": ObjectId(),
        "value": 391_035_000_000.0,
        "accession_number": "0000320193-26-000050",
        "form_type": "10-K",
        "filing_date": "2026-10-30",
        "is_revised": True,
        "revisions": [
            {
                "value": 391_035_000_000.0,
                "accession_number": "0000320193-26-000050",
                "form_type": "10-K",
                "filing_date": "2026-10-30",
                "decimals": "-6",
                "role": "comparative_revision",
            }
        ],
    }
    # Now someone backfills the older FY2025 10-K (394,328M, filed 2025-11-01)
    res = merge_value_observation(
        existing_doc,
        value=394_328_000_000.0,
        form_type="10-K",
        accession_number="0000320193-25-000079",
        filing_date="2025-11-01",
        decimals="-6",
        is_comparative=False,
    )
    assert res["action"] == "update"
    # Newer revised value wins top-level value; older filing anchors as_reported!
    assert res["value"] == 391_035_000_000.0
    assert res["as_reported"]["value"] == 394_328_000_000.0
    assert res["as_reported"]["accession_number"] == "0000320193-25-000079"
    assert res["is_revised"] is True
    assert [r["accession_number"] for r in res["revisions"]] == [
        "0000320193-25-000079",
        "0000320193-26-000050",
    ]


def test_same_accession_reload_idempotency():
    doc = {
        "_id": ObjectId(),
        "value": 1000.0,
        "accession_number": "0000320193-26-000020",
        "form_type": "10-Q",
        "filing_date": "2026-07-31",
        "as_reported": {
            "value": 1000.0,
            "accession_number": "0000320193-26-000020",
            "form_type": "10-Q",
        },
        "is_revised": False,
        "revisions": [
            {
                "value": 1000.0,
                "accession_number": "0000320193-26-000020",
                "form_type": "10-Q",
                "filing_date": "2026-07-31",
                "role": "original_primary",
            }
        ],
    }
    res = merge_value_observation(
        doc,
        value=1000.0,
        form_type="10-Q",
        accession_number="0000320193-26-000020",
        filing_date="2026-07-31",
    )
    assert res["is_revised"] is False
    assert len(res["revisions"]) == 1


def test_decimals_rounding_guard_blocks_false_revision_and_keeps_precision():
    # Prior 10-Q reported in thousands (-3): $143,000,412,000
    # Later 10-K comparative reported in millions (-6): $143,000,000,000 (diff = $412k <= $550k half-million)
    assert (
        is_within_rounding_tolerance(143_000_412_000.0, 143_000_000_000.0, "-3", "-6")
        is True
    )
    # Genuine $2M change exceeds $550k rounding tolerance:
    assert (
        is_within_rounding_tolerance(143_000_412_000.0, 141_000_000_000.0, "-3", "-6")
        is False
    )

    existing = {
        "_id": ObjectId(),
        "value": 143_000_412_000.0,
        "accession_number": "0000320193-25-000010",
        "form_type": "10-Q",
        "filing_date": "2025-05-02",
        "decimals": "-3",
        "as_reported": {
            "value": 143_000_412_000.0,
            "accession_number": "0000320193-25-000010",
            "decimals": "-3",
        },
        "is_revised": False,
    }
    res = merge_value_observation(
        existing,
        value=143_000_000_000.0,
        form_type="10-Q",
        accession_number="0000320193-26-000020",
        filing_date="2026-05-01",
        decimals="-6",
        is_comparative=True,
    )
    assert res["action"] == "skip"
    assert res["value"] == 143_000_412_000.0
    assert res["is_revised"] is False


def test_8k_preliminary_to_10q_primary_locks_as_reported_without_revision():
    existing_8k = {
        "_id": ObjectId(),
        "value": 100_000_000.0,
        "accession_number": "0000320193-26-000018",
        "form_type": "8-K",
        "filing_date": "2026-07-28",
        "earning_data": True,
    }
    res = merge_value_observation(
        existing_8k,
        value=100_500_000.0,
        form_type="10-Q",
        accession_number="0000320193-26-000020",
        filing_date="2026-07-31",
        decimals="-5",
    )
    assert res["action"] == "update"
    assert res["value"] == 100_500_000.0
    assert res["as_reported"]["value"] == 100_500_000.0
    assert res["as_reported"]["form_type"] == "10-Q"
    assert res["is_revised"] is False
    assert len(res["revisions"]) == 2
    assert [r["role"] for r in res["revisions"]] == [
        "preliminary_earnings",
        "original_primary",
    ]


def test_comparative_extractor_routes_10q_bs_to_annual_and_income_to_quarterly():
    company_doc = {"corporate_info": {"fiscal_year_end": "0927"}}
    # Q3 FY2026 10-Q (ended 2026-06-27):
    # - Income has 3M comparative ended 2025-06-28 (Q3 FY2025) + 9M YTD comparative (ignored on income)
    # - Balance Sheet has instant comparative as of 2025-09-27 (FY2025 Annual end!)
    inc_slices = extract_comparative_period_slices(
        [
            {
                "concept": "us-gaap:Revenues",
                "label": "Net sales",
                "value": 90_000.0,
                "comparative_facts": [
                    {
                        "concept": "us-gaap:Revenues",
                        "value": 85_777.0,
                        "period_type": "duration",
                        "start_date": "2025-03-30",
                        "end_date": "2025-06-28",
                        "decimals": "-6",
                    },
                    {
                        "concept": "us-gaap:Revenues",
                        "value": 296_000.0,
                        "period_type": "duration",
                        "start_date": "2024-09-29",
                        "end_date": "2025-06-28",
                        "decimals": "-6",
                    },
                ],
            }
        ],
        statement_type="income",
        form_type="10-Q",
        primary_reporting_period={
            "fiscal_year": 2026,
            "quarter": 3,
            "period_date": "2026-06-27",
        },
        company_doc=company_doc,
    )
    assert len(inc_slices) == 1
    assert inc_slices[0]["target_form_type"] == "10-Q"
    assert inc_slices[0]["period_kind"] == "quarterly"
    assert inc_slices[0]["reporting_period"]["fiscal_year"] == 2025
    assert inc_slices[0]["reporting_period"]["quarter"] == 3
    assert inc_slices[0]["concepts"][0]["value"] == 85_777.0

    bs_slices = extract_comparative_period_slices(
        [
            {
                "concept": "us-gaap:Assets",
                "label": "Total assets",
                "value": 350_000.0,
                "comparative_facts": [
                    {
                        "concept": "us-gaap:Assets",
                        "value": 364_980.0,
                        "period_type": "instant",
                        "end_date": "2025-09-27",
                        "decimals": "-6",
                    }
                ],
            }
        ],
        statement_type="balancesheet",
        form_type="10-Q",
        primary_reporting_period={
            "fiscal_year": 2026,
            "quarter": 3,
            "period_date": "2026-06-27",
        },
        company_doc=company_doc,
    )
    assert len(bs_slices) == 1
    assert bs_slices[0]["target_form_type"] == "10-K"
    assert bs_slices[0]["period_kind"] == "annual"
    assert bs_slices[0]["reporting_period"]["fiscal_year"] == 2025


def test_comparative_validation_drops_imbalanced_comparative_bs():
    b = StatementBundle(
        company_cik="0000320193",
        statement_type="balancesheet",
        form_type="10-K",
        reporting_period={"fiscal_year": 2026, "period_date": "2026-09-26"},
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        comparative_periods=[
            {
                "target_form_type": "10-K",
                "period_kind": "annual",
                "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
                "concepts": [
                    {"concept": "us-gaap:Assets", "value": 1000.0},
                    {
                        "concept": "us-gaap:LiabilitiesAndStockholdersEquity",
                        "value": 500.0,
                    },
                ],
                "dimensional_facts": [],
            }
        ],
    )
    warnings = filter_valid_comparative_slices([b])
    assert len(warnings) == 1
    assert b.comparative_periods == []


def test_fill_revised_mode_only_writes_genuinely_revised_existing_rows():
    rev_cid = ObjectId()
    cost_cid = ObjectId()
    stored_concepts = {
        "us-gaap:Revenues": {
            "_id": rev_cid,
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
        },
        "us-gaap:CostOfRevenue": {
            "_id": cost_cid,
            "concept": "us-gaap:CostOfRevenue",
            "path": "002",
            "order_key": "b",
        },
    }
    # Existing FY2025 stored values: Revenue=1000 (will be revised to 950), Cost=600 (unchanged!)
    stored_fy25_values = {
        rev_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": rev_cid,
            "value": 1000.0,
            "accession_number": "0000320193-25-000079",
            "form_type": "10-K",
            "filing_date": "2025-11-01",
            "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
        },
        cost_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": cost_cid,
            "value": 600.0,
            "accession_number": "0000320193-25-000079",
            "form_type": "10-K",
            "filing_date": "2025-11-01",
            "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
        },
    }
    stored_fy26_values = {
        rev_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": rev_cid,
            "value": 1100.0,
            "accession_number": "0000320193-26-000050",
            "form_type": "10-K",
            "filing_date": "2026-10-30",
            "reporting_period": {"fiscal_year": 2026, "period_date": "2026-09-26"},
        },
        cost_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": cost_cid,
            "value": 650.0,
            "accession_number": "0000320193-26-000050",
            "form_type": "10-K",
            "filing_date": "2026-10-30",
            "reporting_period": {"fiscal_year": 2026, "period_date": "2026-09-26"},
        },
    }

    service = FinancialNormalizationService.__new__(FinancialNormalizationService)
    service.concept_cache = {}
    service.last_write_failures = []
    service.rows_of_statement = {}
    service.last_revisions = []
    service._ensure_company_in_target_from_dict = MagicMock()
    service._resolve_concept_alias = MagicMock(return_value=None)
    service._create_concept = MagicMock(
        side_effect=AssertionError("must never create concepts")
    )

    concept_repo = MagicMock()
    concept_repo.find_existing.side_effect = lambda cik, st, c, **kw: (
        stored_concepts.get(c)
    )
    concept_repo.find_by_id.side_effect = lambda oid: next(
        (v for v in stored_concepts.values() if v["_id"] == oid), None
    )

    value_repo = MagicMock()
    value_repo.collection.find_one.return_value = {
        "_id": ObjectId()
    }  # FY2025 already loaded

    def _find_val(cid, rp, **kw):
        fy = rp.get("fiscal_year")
        if fy == 2025:
            return stored_fy25_values.get(cid)
        if fy == 2026:
            return stored_fy26_values.get(cid)
        return None

    value_repo.find_existing_value.side_effect = _find_val
    service._get_concept_repo_by_form_type = MagicMock(return_value=concept_repo)
    service._get_value_repo_by_form_type = MagicMock(return_value=value_repo)

    bundle = StatementBundle(
        company_cik="0000320193",
        statement_type="income",
        form_type="10-K",
        accession_number="0000320193-26-000050",
        filing_date="2026-10-30",
        reporting_period={"fiscal_year": 2026, "period_date": "2026-09-26"},
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=[
            {
                "concept": "us-gaap:Revenues",
                "label": "Revenues",
                "value": 1100.0,
                "period": "2026-09-26",
                "fact_id": "f1",
                "context_id": "c26",
            },
            {
                "concept": "us-gaap:CostOfRevenue",
                "label": "Cost",
                "value": 650.0,
                "period": "2026-09-26",
                "fact_id": "f2",
                "context_id": "c26",
            },
            {
                "concept": "us-gaap:BrandNewLine",
                "label": "Brand New",
                "value": 50.0,
                "period": "2026-09-26",
                "fact_id": "f3",
                "context_id": "c26",
            },
        ],
        comparative_periods=[
            {
                "target_form_type": "10-K",
                "period_kind": "annual",
                "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
                "concepts": [
                    {
                        "concept": "us-gaap:Revenues",
                        "label": "Revenues",
                        "value": 950.0,
                        "period": "2025-09-27",
                        "fact_id": "f4",
                        "context_id": "c25",
                    },
                    {
                        "concept": "us-gaap:CostOfRevenue",
                        "label": "Cost",
                        "value": 600.0,
                        "period": "2025-09-27",
                        "fact_id": "f5",
                        "context_id": "c25",
                    },
                ],
                "dimensional_facts": [],
            }
        ],
    )

    source_html = """
    <xbrli:context id="c26"><xbrli:period><xbrli:startDate>2025-09-28</xbrli:startDate><xbrli:endDate>2026-09-26</xbrli:endDate></xbrli:period></xbrli:context>
    <xbrli:context id="c25"><xbrli:period><xbrli:startDate>2024-09-29</xbrli:startDate><xbrli:endDate>2025-09-27</xbrli:endDate></xbrli:period></xbrli:context>
    <table>
      <tr><td><ix:nonFraction id="f1" name="us-gaap:Revenues" contextRef="c26">1,100</ix:nonFraction></td>
          <td><ix:nonFraction id="f4" name="us-gaap:Revenues" contextRef="c25">950</ix:nonFraction></td></tr>
      <tr><td><ix:nonFraction id="f2" name="us-gaap:CostOfRevenue" contextRef="c26">650</ix:nonFraction></td>
          <td><ix:nonFraction id="f5" name="us-gaap:CostOfRevenue" contextRef="c25">600</ix:nonFraction></td></tr>
      <tr><td><ix:nonFraction id="f3" name="us-gaap:BrandNewLine" contextRef="c26">50</ix:nonFraction></td><td></td></tr>
    </table>
    """

    wrote = service.persist_statement_bundle(
        bundle,
        allow_new_concepts=False,
        enable_revisions=True,
        only_if_revised=True,
        source_html=source_html,
    )
    assert wrote is True
    # Zero concept updates or creations, zero inserts!
    concept_repo.collection.update_one.assert_not_called()
    value_repo.collection.insert_one.assert_not_called()
    # Strictly ONE value_repo.collection.update_one call: ONLY FY2025 Revenues (1000 -> 950)!
    assert value_repo.collection.update_one.call_count == 1
    upd_filter, upd_op = value_repo.collection.update_one.call_args.args
    assert upd_filter == {"_id": stored_fy25_values[rev_cid]["_id"]}
    assert upd_op["$set"]["value"] == 950.0
    assert upd_op["$set"]["is_revised"] is True
    assert upd_op["$set"]["as_reported"]["value"] == 1000.0
    assert len(service.last_revisions) == 1
    assert service.last_revisions[0]["fiscal_year"] == 2025


def test_fill_revised_mode_also_fills_an_empty_past_cell_as_a_revision():
    rev_cid = ObjectId()
    cost_cid = ObjectId()
    stored_concepts = {
        "us-gaap:Revenues": {
            "_id": rev_cid,
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
        },
        "us-gaap:CostOfRevenue": {
            "_id": cost_cid,
            "concept": "us-gaap:CostOfRevenue",
            "path": "002",
            "order_key": "b",
        },
    }
    # Existing FY2025 stored values: Revenue=1000 (will be revised to 950), Cost=600 (unchanged!)
    stored_fy25_values = {
        rev_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": rev_cid,
            "value": 1000.0,
            "accession_number": "0000320193-25-000079",
            "form_type": "10-K",
            "filing_date": "2025-11-01",
            "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
        },
        cost_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": cost_cid,
            "value": 600.0,
            "accession_number": "0000320193-25-000079",
            "form_type": "10-K",
            "filing_date": "2025-11-01",
            "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
        },
    }
    stored_fy26_values = {
        rev_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": rev_cid,
            "value": 1100.0,
            "accession_number": "0000320193-26-000050",
            "form_type": "10-K",
            "filing_date": "2026-10-30",
            "reporting_period": {"fiscal_year": 2026, "period_date": "2026-09-26"},
        },
        cost_cid: {
            "_id": ObjectId(),
            "cik": "0000320193",
            "concept_id": cost_cid,
            "value": 650.0,
            "accession_number": "0000320193-26-000050",
            "form_type": "10-K",
            "filing_date": "2026-10-30",
            "reporting_period": {"fiscal_year": 2026, "period_date": "2026-09-26"},
        },
    }

    stored_fy25_values.pop(cost_cid)  # the filing now reports a figure nobody did

    service = FinancialNormalizationService.__new__(FinancialNormalizationService)
    service.concept_cache = {}
    service.last_write_failures = []
    service.rows_of_statement = {}
    service.last_revisions = []
    service._ensure_company_in_target_from_dict = MagicMock()
    service._resolve_concept_alias = MagicMock(return_value=None)
    service._create_concept = MagicMock(
        side_effect=AssertionError("must never create concepts")
    )

    concept_repo = MagicMock()
    concept_repo.find_existing.side_effect = lambda cik, st, c, **kw: (
        stored_concepts.get(c)
    )
    concept_repo.find_by_id.side_effect = lambda oid: next(
        (v for v in stored_concepts.values() if v["_id"] == oid), None
    )

    value_repo = MagicMock()
    value_repo.collection.find_one.return_value = {
        "_id": ObjectId()
    }  # FY2025 already loaded

    def _find_val(cid, rp, **kw):
        fy = rp.get("fiscal_year")
        if fy == 2025:
            return stored_fy25_values.get(cid)
        if fy == 2026:
            return stored_fy26_values.get(cid)
        return None

    value_repo.find_existing_value.side_effect = _find_val
    service._get_concept_repo_by_form_type = MagicMock(return_value=concept_repo)
    service._get_value_repo_by_form_type = MagicMock(return_value=value_repo)

    bundle = StatementBundle(
        company_cik="0000320193",
        statement_type="income",
        form_type="10-K",
        accession_number="0000320193-26-000050",
        filing_date="2026-10-30",
        reporting_period={"fiscal_year": 2026, "period_date": "2026-09-26"},
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=[
            {
                "concept": "us-gaap:Revenues",
                "label": "Revenues",
                "value": 1100.0,
                "period": "2026-09-26",
                "fact_id": "f1",
                "context_id": "c26",
            },
            {
                "concept": "us-gaap:CostOfRevenue",
                "label": "Cost",
                "value": 650.0,
                "period": "2026-09-26",
                "fact_id": "f2",
                "context_id": "c26",
            },
            {
                "concept": "us-gaap:BrandNewLine",
                "label": "Brand New",
                "value": 50.0,
                "period": "2026-09-26",
                "fact_id": "f3",
                "context_id": "c26",
            },
        ],
        comparative_periods=[
            {
                "target_form_type": "10-K",
                "period_kind": "annual",
                "reporting_period": {"fiscal_year": 2025, "period_date": "2025-09-27"},
                "concepts": [
                    {
                        "concept": "us-gaap:Revenues",
                        "label": "Revenues",
                        "value": 950.0,
                        "period": "2025-09-27",
                        "fact_id": "f4",
                        "context_id": "c25",
                    },
                    {
                        "concept": "us-gaap:CostOfRevenue",
                        "label": "Cost",
                        "value": 600.0,
                        "period": "2025-09-27",
                        "fact_id": "f5",
                        "context_id": "c25",
                    },
                ],
                "dimensional_facts": [],
            }
        ],
    )

    source_html = """
    <xbrli:context id="c26"><xbrli:period><xbrli:startDate>2025-09-28</xbrli:startDate><xbrli:endDate>2026-09-26</xbrli:endDate></xbrli:period></xbrli:context>
    <xbrli:context id="c25"><xbrli:period><xbrli:startDate>2024-09-29</xbrli:startDate><xbrli:endDate>2025-09-27</xbrli:endDate></xbrli:period></xbrli:context>
    <table>
      <tr><td><ix:nonFraction id="f1" name="us-gaap:Revenues" contextRef="c26">1,100</ix:nonFraction></td>
          <td><ix:nonFraction id="f4" name="us-gaap:Revenues" contextRef="c25">950</ix:nonFraction></td></tr>
      <tr><td><ix:nonFraction id="f2" name="us-gaap:CostOfRevenue" contextRef="c26">650</ix:nonFraction></td>
          <td><ix:nonFraction id="f5" name="us-gaap:CostOfRevenue" contextRef="c25">600</ix:nonFraction></td></tr>
      <tr><td><ix:nonFraction id="f3" name="us-gaap:BrandNewLine" contextRef="c26">50</ix:nonFraction></td><td></td></tr>
    </table>
    """

    wrote = service.persist_statement_bundle(
        bundle,
        allow_new_concepts=False,
        enable_revisions=True,
        only_if_revised=True,
        source_html=source_html,
    )
    assert wrote is True
    # Revenue 1000 -> 950 is still a revision; the empty Cost cell is filled as one (D-230)
    concept_repo.collection.update_one.assert_not_called()
    assert value_repo.collection.update_one.call_count == 1
    (filled,) = [c.args[0] for c in value_repo.collection.insert_one.call_args_list]
    assert filled["concept_id"] == cost_cid and filled["value"] == 600.0
    assert filled["is_revised"] is True and "as_reported" not in filled
    assert filled["revised_info"]["previous_value"] is None


def test_backfill_service_skips_uninserted_company_and_expands_amendments():
    assert expand_forms_with_amendments(["10-K", "10-Q"]) == [
        "10-K",
        "10-K/A",
        "10-Q",
        "10-Q/A",
    ]

    fake_db = {
        "normalized_concepts_quarterly": MagicMock(
            find_one=MagicMock(return_value=None)
        ),
        "normalized_concepts_annual": MagicMock(find_one=MagicMock(return_value=None)),
    }
    fake_app = MagicMock()
    fake_app._norm_service.db_connection.target_db = fake_db
    res = backfill_revised_values_for_company(fake_app, "0009999999", ticker="NEWCO")
    assert res["skipped"] is True
    assert res["reason"] == "company_not_in_db"
    fake_app.sec_client.get_company_submissions.assert_not_called()


def test_q4_calculator_propagates_revised_and_preserves_as_reported():
    a_cid = ObjectId()
    q_cid = ObjectId()

    inserted_docs = []
    qv_col = MagicMock()
    qv_col.find.return_value = [
        {
            "concept_id": q_cid,
            "reporting_period": {"quarter": 1},
            "value": 200.0,
            "as_reported": {"value": 200.0},
        },
        {
            "concept_id": q_cid,
            "reporting_period": {"quarter": 2},
            "value": 250.0,
            "as_reported": {"value": 250.0},
        },
        {
            "concept_id": q_cid,
            "reporting_period": {"quarter": 3},
            "value": 300.0,
            "as_reported": {"value": 300.0},
        },
    ]
    qv_col.find_one.return_value = None
    qv_col.insert_one.side_effect = lambda d: inserted_docs.append(d)

    db = {
        "normalized_concepts_annual": MagicMock(
            find=MagicMock(
                return_value=[
                    {
                        "_id": a_cid,
                        "concept": "us-gaap:Revenues",
                        "abstract": False,
                        "line_id": "ln_rev",
                    }
                ]
            )
        ),
        "concept_values_annual": MagicMock(
            find=MagicMock(
                side_effect=lambda q=None, *a, **kw: (
                    [
                        {
                            "concept_id": a_cid,
                            "cik": "0000320193",
                            "statement_type": "income",
                            "form_type": "10-K",
                            "accession_number": "0000320193-26-000050",
                            "reporting_period": {
                                "fiscal_year": 2025,
                                "period_date": "2025-09-27",
                            },
                            # Revised FY25 = 1100 vs As-Reported FY25 = 1150 => Revised Q4 = 350 vs As-Reported Q4 = 400!
                            "value": 1100.0,
                            "is_revised": True,
                            "as_reported": {
                                "value": 1150.0,
                                "accession_number": "0000320193-25-000079",
                                "form_type": "10-K",
                            },
                        }
                    ]
                    if (q or {}).get("statement_type") == "income"
                    else []
                )
            )
        ),
        "normalized_concepts_quarterly": MagicMock(
            find=MagicMock(
                return_value=[
                    {
                        "_id": q_cid,
                        "concept": "us-gaap:Revenues",
                        "dimension_concept": False,
                        "line_id": "ln_rev",
                    }
                ]
            )
        ),
        "concept_values_quarterly": qv_col,
        "stock_splits": MagicMock(find=MagicMock(return_value=[])),
    }

    auto_calculate_q4_for_fiscal_year(db, "0000320193", 2025)
    (doc,) = inserted_docs
    assert doc["value"] == 350.0
    assert doc["as_reported"]["value"] == 400.0


def test_legacy_doc_hydrates_original_filing_date_never_borrows_comparative_date():
    from gotham.application.normalization.service import (
        FinancialNormalizationService,
    )

    svc = FinancialNormalizationService.__new__(FinancialNormalizationService)
    svc.register_filing_dates(
        {
            "0001652044-26-000018": "2026-02-05",
            "0001652044-26-000048": "2026-04-30",
        }
    )
    legacy_doc = {
        "_id": ObjectId(),
        "value": 100.0,
        "form_type": "10-K",
        "accession_number": "0001652044-26-000018",
        # filing_date intentionally absent (legacy record)
    }
    hydrated = svc._hydrate_existing_filing_dates(legacy_doc)
    assert hydrated["filing_date"] == "2026-02-05"

    merged = merge_value_observation(
        hydrated,
        value=120.0,
        form_type="10-Q",
        accession_number="0001652044-26-000048",
        filing_date="2026-04-30",
        is_comparative=True,
        only_if_revised=True,
    )
    assert merged["action"] == "update"
    assert merged["is_revised"] is True
    assert merged["as_reported"]["accession_number"] == "0001652044-26-000018"
    assert merged["as_reported"]["filing_date"] == "2026-02-05"
    assert merged["revised_info"]["revised_by_accession"] == "0001652044-26-000048"
    assert merged["revised_info"]["revised_filing_date"] == "2026-04-30"
    assert merged["revisions"][0]["filing_date"] == "2026-02-05"
    assert merged["revisions"][1]["filing_date"] == "2026-04-30"


def test_q4_balancesheet_preserves_filing_dates_and_revisions():
    a_cid = ObjectId()
    q_cid = ObjectId()
    inserted_docs = []

    qv_col = MagicMock()
    qv_col.find_one = MagicMock(return_value=None)
    qv_col.insert_one = MagicMock(side_effect=lambda doc: inserted_docs.append(doc))

    revs = [
        {
            "value": 133_312_000.0,
            "accession_number": "0001321655-23-000011",
            "form_type": "10-K",
            "filing_date": "2023-02-20",
            "role": "original_primary",
        },
        {
            "value": 149_556_000.0,
            "accession_number": "0001321655-23-000090",
            "form_type": "10-Q",
            "filing_date": "2023-08-07",
            "role": "comparative_revision",
        },
    ]
    db = {
        "normalized_concepts_annual": MagicMock(
            find=MagicMock(
                return_value=[
                    {
                        "_id": a_cid,
                        "concept": "us-gaap:PrepaidExpenseAndOtherAssetsCurrent",
                        "abstract": False,
                        "line_id": "ln_prepaid",
                    }
                ]
            )
        ),
        "concept_values_annual": MagicMock(
            find=MagicMock(
                side_effect=lambda q=None: (
                    [
                        {
                            "_id": ObjectId(),
                            "concept_id": a_cid,
                            "cik": "0001321655",
                            "statement_type": "balancesheet",
                            "form_type": "10-K",
                            "accession_number": "0001321655-23-000090",
                            "filing_date": "2023-08-07",
                            "reporting_period": {
                                "fiscal_year": 2022,
                                "period_date": "2022-12-31",
                            },
                            "value": 149_556_000.0,
                            "is_revised": True,
                            "as_reported": {
                                "value": 133_312_000.0,
                                "accession_number": "0001321655-23-000011",
                                "form_type": "10-K",
                                "filing_date": "2023-02-20",
                            },
                            "revised_info": {
                                "previous_value": 133_312_000.0,
                                "delta": 16_244_000.0,
                                "delta_pct": 0.121849,
                                "revised_by_accession": "0001321655-23-000090",
                                "revised_by_form": "10-Q",
                                "revised_filing_date": "2023-08-07",
                                "revision_source": "comparative_period",
                            },
                            "revisions": revs,
                            "sec_html_sign": {
                                "fact_id": "f-10",
                                "context_id": "c-1",
                                "concept": "us-gaap:PrepaidExpenseAndOtherAssetsCurrent",
                                "displayed_text": "149,556",
                            },
                        }
                    ]
                    if (q or {}).get("statement_type") == "balancesheet"
                    else []
                )
            )
        ),
        "normalized_concepts_quarterly": MagicMock(
            find=MagicMock(
                return_value=[
                    {
                        "_id": q_cid,
                        "concept": "us-gaap:PrepaidExpenseAndOtherAssetsCurrent",
                        "dimension_concept": False,
                        "line_id": "ln_prepaid",
                    }
                ]
            )
        ),
        "concept_values_quarterly": qv_col,
        "stock_splits": MagicMock(find=MagicMock(return_value=[])),
    }

    written = auto_calculate_q4_for_fiscal_year(
        db, "0001321655", 2022, statement_types=["balancesheet"]
    )
    assert written == {"balancesheet": 1}
    assert len(inserted_docs) == 1
    doc = inserted_docs[0]
    assert doc["filing_date"] == "2023-08-07"
    assert doc["as_reported"]["filing_date"] == "2023-02-20"
    assert doc["revised_info"]["revised_filing_date"] == "2023-08-07"
    assert doc["revised_info"]["revision_source"] == "comparative_period"
    assert len(doc["revisions"]) == 2
    assert doc["revisions"][0]["filing_date"] == "2023-02-20"
    assert doc["revisions"][1]["filing_date"] == "2023-08-07"
