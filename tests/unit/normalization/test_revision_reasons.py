"""Revision reasons (D-152): recast categories, amendments without a note,
the 8-K Item 4.02 window and sign conventions in comparative columns."""

from __future__ import annotations

import pytest

from gotham.application.normalization.revisions import evidence as ev_mod
from gotham.application.normalization.revisions.evidence import (
    COMPARATIVE_CHANGE_UNCONFIRMED,
    CONFIRMED,
    EVIDENCE_8K_ITEM_4_02,
    EVIDENCE_AMENDMENT,
    FORMAL_RESTATEMENT,
    PROBABLE,
    classify_revision,
)
from gotham.application.normalization.revisions.revision_tracker import (
    merge_value_observation,
)

BASE = dict(
    original_value=100_000_000.0,
    latest_value=120_000_000.0,
    original_filing_date="2023-02-01",
    revising_form_type="10-K",
    revising_accession="A2",
    revising_filing_date="2024-02-01",
    concept="us-gaap:Revenues",
    label="Revenue",
)

# ── recast categories ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("line", "category"),
    [
        (
            "Prior period results have been retrospectively adjusted to reflect "
            "discontinued operations.",
            "DISCONTINUED_OPERATIONS",
        ),
        (
            "We adopted ASU 2023-07 on a full retrospective basis; prior periods "
            "have been recast.",
            "ACCOUNTING_CHANGE",
        ),
        (
            "Prior period segment information has been recast to reflect the new "
            "reportable segments.",
            "SEGMENT_RECAST",
        ),
    ],
)
def test_a_recast_gets_its_own_category(line, category):
    ev = classify_revision(**BASE, visible_lines=[line])
    assert (ev.revision_type, ev.verification_status) == (category, PROBABLE)
    assert ev.evidence_text and line[:30] in ev.evidence_text


SPLIT = "All share and per share amounts reflect the 4-for-1 stock split retroactively."


def test_a_stock_split_explains_a_per_share_change_by_the_split_ratio():
    ev = classify_revision(
        **{
            **BASE,
            "original_value": 8.0,
            "latest_value": 2.0,
            "concept": "us-gaap:EarningsPerShareBasic",
            "label": "Basic earnings per share",
        },
        visible_lines=[SPLIT],
    )
    assert ev.revision_type == "STOCK_SPLIT"


def test_a_stock_split_does_not_explain_a_revenue_change():
    ev = classify_revision(**BASE, visible_lines=[SPLIT])
    assert ev.revision_type == COMPARATIVE_CHANGE_UNCONFIRMED


# ── amendments ──────────────────────────────────────────────────────────────


def test_an_amendment_without_a_note_is_not_called_a_formal_restatement():
    ev = classify_revision(**{**BASE, "revising_form_type": "10-K/A"})
    assert ev.revision_type == COMPARATIVE_CHANGE_UNCONFIRMED
    assert ev.evidence_type == EVIDENCE_AMENDMENT
    assert "10-K/A" in (ev.evidence_text or "")


def test_an_amendment_with_an_error_note_stays_a_formal_restatement():
    ev = classify_revision(
        **{**BASE, "revising_form_type": "10-K/A"},
        visible_lines=["We identified an immaterial error in prior period revenue."],
    )
    assert (ev.revision_type, ev.verification_status) == (FORMAL_RESTATEMENT, CONFIRMED)


# ── 8-K Item 4.02 window ────────────────────────────────────────────────────


def test_item_402_is_found_when_the_original_date_is_wrong():
    ev = classify_revision(
        **{**BASE, "original_filing_date": "2024-02-01"},
        period_end="2022-12-31",
        item_402_filings=[
            {"filing_date": "2023-10-01", "accession_number": "E1", "form_type": "8-K"}
        ],
        fetch_8k_body=False,
    )
    assert ev.evidence_type == EVIDENCE_8K_ITEM_4_02


def test_item_402_before_the_period_end_is_ignored():
    ev = classify_revision(
        **{**BASE, "original_filing_date": None},
        period_end="2022-12-31",
        item_402_filings=[
            {"filing_date": "2022-06-01", "accession_number": "E0", "form_type": "8-K"}
        ],
        fetch_8k_body=False,
    )
    assert ev.evidence_type != EVIDENCE_8K_ITEM_4_02


def test_the_original_date_comes_from_sec_accession_dates(monkeypatch):
    from gotham.application.normalization.service_revision import (
        RevisionContextMixin,
    )

    seen = {}

    def fake_classify(**kw):
        seen.update(kw)
        return ev_mod.RevisionEvidence(
            revision_type=COMPARATIVE_CHANGE_UNCONFIRMED,
            verification_status=ev_mod.UNVERIFIED,
            evidence_type=ev_mod.EVIDENCE_NONE,
        )

    monkeypatch.setattr(ev_mod, "classify_revision", fake_classify)

    class Svc:
        _accession_filing_dates = {"A1": "2023-02-01"}

    merged = {
        "is_revised": True,
        "value": 120e6,
        "as_reported": {
            "value": 100e6,
            "accession_number": "A1",
            "filing_date": "2024-02-01",
        },
        "revised_info": {"previous_value": 100e6},
    }
    RevisionContextMixin._enrich_revised_info_with_evidence(
        Svc(), "0000320193", merged, object()
    )
    assert seen["original_filing_date"] == "2023-02-01"


# ── sign convention in comparative columns ──────────────────────────────────


def _replay(*filed):
    """The stored value after each filing's figure: the first original, then later ones."""
    doc, seen = None, []
    for i, value in enumerate(filed):
        merged = merge_value_observation(
            doc,
            value=value,
            form_type="10-K",
            accession_number=f"A{i}",
            filing_date=f"{2021 + i}-02-01",
            decimals="-6",
            is_comparative=i > 0,
            only_if_revised=i > 0,
            fill_missing=i > 0,
        )
        if merged["action"] != "skip":
            doc = {
                **(doc or {}),
                **{
                    k: merged[k]
                    for k in (
                        "value",
                        "is_revised",
                        "as_reported",
                        "revised_info",
                        "revisions",
                    )
                },
                "accession_number": merged["winning_revision"]["accession_number"],
            }
        seen.append(doc["value"])
    return doc, seen


def test_a_profit_restated_as_a_loss_keeps_the_sign_it_was_filed_with():
    doc, _ = _replay(100e6, -130e6)
    assert doc["is_revised"] is True
    assert doc["value"] == -130e6
    assert doc["revised_info"]["delta"] == -230e6


def test_the_same_size_with_the_other_sign_is_still_a_convention():
    doc, _ = _replay(-5_477e6, 5_477e6)
    assert doc["value"] == -5_477e6 and doc["is_revised"] is False


@pytest.mark.parametrize("printed, kept", [(True, 1_572e3), (False, -1_572e3)])
def test_the_same_filing_read_again_corrects_its_sign_from_the_page(printed, kept):
    """D-321: the filing prints 1,572; an earlier load stored it as -1,572."""
    doc, _ = _replay(887e3, -1_572e3)
    doc["revised_info"] = {**doc["revised_info"], "revision_type": "RESTATED"}
    again = merge_value_observation(
        doc,
        value=1_572e3,
        form_type="10-K",
        accession_number=doc["revisions"][-1]["accession_number"],
        filing_date=doc["revisions"][-1]["filing_date"],
        is_comparative=True,
        only_if_revised=True,
        sign_is_printed=printed,
    )
    stored = doc["value"] if again["action"] == "skip" else again["value"]
    assert stored == kept


@pytest.mark.parametrize("filed", [(-127e6, 105e6, -127e6), (-44e6, 7e6, -44e6)])
def test_a_later_filing_that_goes_back_to_the_original_clears_the_revision(filed):
    doc, seen = _replay(*filed)
    assert seen == list(filed)
    assert doc["is_revised"] is False and doc["revised_info"] is None
    assert doc["as_reported"]["value"] == filed[0]
    assert [r["value"] for r in doc["revisions"]] == list(filed)


def test_going_back_to_a_figure_first_reported_later_is_still_a_revision():
    first = merge_value_observation(
        None,
        value=7e6,
        form_type="10-K",
        accession_number="A1",
        filing_date="2022-02-01",
        is_comparative=True,
        only_if_revised=True,
        fill_missing=True,
    )
    doc = {k: first[k] for k in ("value", "is_revised", "revised_info", "revisions")}
    for year, value in ((2023, 9e6), (2024, 7e6)):
        merged = merge_value_observation(
            doc,
            value=value,
            form_type="10-K",
            accession_number=f"A{year}",
            filing_date=f"{year}-02-01",
            is_comparative=True,
            only_if_revised=True,
        )
        doc = {
            k: merged[k] for k in ("value", "is_revised", "revised_info", "revisions")
        }
        assert doc["value"] == value and doc["is_revised"] is True
    assert doc["revised_info"]["revision_source"] == "reported_later"
    assert doc["revised_info"]["previous_value"] is None


# ── split-adjusted per-share values ─────────────────────────────────────────


def test_a_split_adjusted_eps_in_a_later_filing_is_a_revision():
    pre_split = {
        "value": 18.27,
        "accession_number": "A1",
        "form_type": "10-K",
        "filing_date": "2023-02-01",
        "decimals": "2",
    }
    merged = merge_value_observation(
        pre_split,
        value=0.9135,
        form_type="10-K",
        accession_number="A2",
        filing_date="2024-02-01",
        is_comparative=True,
        decimals="4",
    )
    assert merged["is_revised"] is True
    assert merged["value"] == 0.9135
    assert merged["as_reported"]["value"] == 18.27


@pytest.mark.parametrize(
    ("line", "before", "after", "label"),
    [
        (
            "On September 13, 2024, we effected a six-for-one forward stock split.",
            19.5,
            3.25,
            "Basic earnings per share",
        ),
        (
            "We effected a one-for-ten reverse stock split of our common stock.",
            0.5,
            5.0,
            "Basic earnings per share",
        ),
        (
            "The 1-for-20 reverse share split took effect in March.",
            0.1,
            2.0,
            "Loss per share",
        ),
        (
            "Per share amounts reflect the share consolidation of 5 shares into 1.",
            1.0,
            5.0,
            "Basic earnings per ordinary share",
        ),
        (
            "Following the share subdivision, each share was split into ten shares.",
            10.0,
            1.0,
            "Earnings per share",
        ),
        (
            "Effective May 1, the ADS ratio changed from one ADS representing two "
            "ordinary shares to one ADS representing eight ordinary shares.",
            1.5,
            6.0,
            "Earnings per ADS",
        ),
    ],
    ids=[
        "six-for-one",
        "reverse-words",
        "reverse-digits",
        "consolidation",
        "subdivision",
        "ads-ratio",
    ],
)
def test_split_wording_used_by_domestic_and_foreign_filers(line, before, after, label):
    ev = classify_revision(
        **{
            **BASE,
            "original_value": before,
            "latest_value": after,
            "concept": "",
            "label": label,
        },
        visible_lines=[line],
    )
    assert ev.revision_type == "STOCK_SPLIT"
