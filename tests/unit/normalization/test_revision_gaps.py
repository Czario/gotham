"""Revision gaps (D-150): every saved revision keeps a reason, and a
generic "amounts were reclassified" sentence alone does not give one."""

from __future__ import annotations

import pytest

from gotham.application.normalization.revisions.evidence import (
    COMPARATIVE_CHANGE_UNCONFIRMED,
    PROBABLE,
    RECLASSIFICATION,
    classify_revision,
)
from gotham.application.normalization.revisions.revision_tracker import (
    merge_value_observation,
)
from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year
from tests.unit.normalization.test_d6_verified_derivation import _q4_db

REASON = {
    "revision_type": RECLASSIFICATION,
    "verification_status": PROBABLE,
    "evidence_type": "FOOTNOTE_DISCLOSURE",
    "evidence_text": "Certain prior period revenue was reclassified.",
    "evidence_accession": "A2",
}

# ── reclassification needs the line item ────────────────────────────────────

BOILERPLATE = (
    "Certain prior period amounts have been reclassified to conform to the "
    "current period presentation."
)


def _classify(lines, label):
    return classify_revision(
        original_value=100_000_000.0,
        latest_value=120_000_000.0,
        revising_form_type="10-K",
        revising_accession="A2",
        revising_filing_date="2024-02-01",
        visible_lines=lines,
        concept="us-gaap:ProceedsFromRepaymentsOfCommercialPaper",
        label=label,
    )


def test_boilerplate_reclassification_is_not_a_reason_for_an_unnamed_line():
    ev = _classify([BOILERPLATE], "Proceeds from commercial paper")
    assert ev.revision_type == COMPARATIVE_CHANGE_UNCONFIRMED
    assert "reclassified" in (ev.evidence_text or "")


def test_reclassification_naming_the_line_is_a_reason():
    lines = [
        BOILERPLATE,
        "Proceeds from commercial paper were reclassified from financing activities.",
    ]
    ev = _classify(lines, "Proceeds from commercial paper")
    assert ev.revision_type == RECLASSIFICATION
    assert ev.verification_status == PROBABLE


# ── a later write keeps the reason ──────────────────────────────────────────


def test_earnings_write_keeps_the_reason_of_an_unchanged_revision():
    existing = {
        "value": 100e6,
        "accession_number": "A2",
        "form_type": "10-K",
        "filing_date": "2024-02-01",
        "is_revised": True,
        "as_reported": {"value": 90e6, "accession_number": "A1", "form_type": "10-Q"},
        "revised_info": {
            "previous_value": 90e6,
            "revised_by_accession": "A2",
            **REASON,
        },
        "revisions": [
            {
                "value": 90e6,
                "accession_number": "A1",
                "form_type": "10-Q",
                "filing_date": "2023-05-01",
                "role": "original_primary",
            },
            {
                "value": 100e6,
                "accession_number": "A2",
                "form_type": "10-K",
                "filing_date": "2024-02-01",
                "role": "comparative_revision",
            },
        ],
    }
    merged = merge_value_observation(
        existing,
        value=100e6,
        form_type="8-K",
        accession_number="E1",
        filing_date="2024-01-20",
        is_earning_release=True,
    )
    assert merged["is_revised"] is True
    for key, value in REASON.items():
        assert merged["revised_info"][key] == value


def test_a_new_revision_does_not_inherit_the_old_reason():
    from gotham.application.normalization.revisions.revision_tracker import (
        _keep_known_reason,
    )

    old = {"previous_value": 90e6, "revised_by_accession": "A2", **REASON}
    newer_filing = {"previous_value": 90e6, "revised_by_accession": "A3"}
    other_original = {"previous_value": 80e6, "revised_by_accession": "A2"}
    assert _keep_known_reason(newer_filing, old) == newer_filing
    assert _keep_known_reason(other_original, old) == other_original
    assert _keep_known_reason(None, old) is None
    assert _keep_known_reason(old, old) is old


# ── a derived Q4 takes the reason of the revised input ──────────────────────


@pytest.mark.parametrize("revised", ["annual", "q2"])
def test_derived_q4_takes_the_reason_of_its_revised_input(revised):
    db, cik = _q4_db()
    if revised == "annual":
        coll, query, original = "concept_values_annual", {}, 1100.0
    else:
        coll, query, original = (
            "concept_values_quarterly",
            {"reporting_period.quarter": 2},
            240.0,
        )
    row = db[coll].find_one(query)
    row.update(
        is_revised=True,
        as_reported={"value": original, "accession_number": "A1", "form_type": "10-K"},
        revised_info={
            "previous_value": original,
            "revised_by_accession": "A2",
            "revised_by_form": "10-K",
            "revision_source": "comparative_period",
            **REASON,
        },
    )

    auto_calculate_q4_for_fiscal_year(db, cik, 2025)

    q4 = db["concept_values_quarterly"].find_one({"reporting_period.quarter": 4})
    assert q4["is_revised"] is True
    assert q4["revised_info"]["revision_source"] == "derived_from_revised"
    for key, value in REASON.items():
        assert q4["revised_info"][key] == value


# ── a known reason is not classified again ──────────────────────────────────


def _enrich(monkeypatch, revised_info):
    from gotham.application.normalization.revisions import evidence
    from gotham.application.normalization.service_revision import (
        RevisionContextMixin,
    )

    calls = []

    def fake_classify(**kw):
        calls.append(kw)
        return evidence.RevisionEvidence(
            revision_type=evidence.COMPARATIVE_CHANGE_UNCONFIRMED,
            verification_status=evidence.UNVERIFIED,
            evidence_type=evidence.EVIDENCE_NONE,
        )

    monkeypatch.setattr(evidence, "classify_revision", fake_classify)
    merged = {"is_revised": True, "value": 100e6, "revised_info": revised_info}
    out = RevisionContextMixin._enrich_revised_info_with_evidence(
        object(), "0000320193", merged, object()
    )
    return out, calls


def test_an_admin_reason_is_never_replaced(monkeypatch):
    admin = {**REASON, "evidence_type": "MANUAL_ADMIN", "updated_by": "admin"}
    out, calls = _enrich(monkeypatch, admin)
    assert calls == [] and out == admin


def test_an_admin_edit_without_a_category_is_never_replaced(monkeypatch):
    admin = {"previous_value": 90e6, "evidence_type": "MANUAL_ADMIN"}
    out, calls = _enrich(monkeypatch, admin)
    assert calls == [] and out == admin


def test_a_revision_with_a_reason_is_not_classified_again(monkeypatch):
    out, calls = _enrich(monkeypatch, dict(REASON))
    assert calls == [] and out == REASON


def test_a_revision_without_a_reason_is_classified(monkeypatch):
    out, calls = _enrich(monkeypatch, {"previous_value": 90e6})
    assert len(calls) == 1
    assert out["revision_type"] == "COMPARATIVE_CHANGE_UNCONFIRMED"
