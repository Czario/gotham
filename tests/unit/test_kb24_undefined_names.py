"""KB-24 (D-116): references to names that do not exist.

Each was frozen in ``ruff-baseline.toml`` (F821/F823) and raised ``NameError``
/ ``UnboundLocalError`` when its branch ran. The runnable ones are pinned
here; the unreachable ones (code after a ``return``) were deleted, and the
F821/F823 entries left the baseline, so ruff now fails on a new one.
"""

from __future__ import annotations

from types import SimpleNamespace

from bson import ObjectId


def test_edgar_manifest_reads_the_fiscal_year_end(monkeypatch):
    """Before: ``_edgar_get_json`` / ``_SUBMISSIONS_URL`` did not exist; the
    NameError was swallowed, so the manifest never knew the fiscal-year end
    and filtered non-calendar filers by calendar year."""
    from gotham.infrastructure.sec import edgar

    asked = []
    monkeypatch.setattr(
        edgar,
        "_fetch_submissions",
        lambda cik: asked.append(cik) or {"fiscalYearEnd": "0630"},
    )
    assert edgar._resolve_fiscal_year_end_for_manifest("0000789019") == "0630"
    assert asked == ["0000789019"]


def test_edgar_manifest_fiscal_year_end_unknown(monkeypatch):
    from gotham.infrastructure.sec import edgar

    for data in (None, {}, {"fiscalYearEnd": "June"}):
        monkeypatch.setattr(edgar, "_fetch_submissions", lambda cik, d=data: d)
        assert edgar._resolve_fiscal_year_end_for_manifest("0000000001") is None

    def boom(cik):
        raise RuntimeError("network guard")

    monkeypatch.setattr(edgar, "_fetch_submissions", boom)
    assert edgar._resolve_fiscal_year_end_for_manifest("0000000001") is None


def test_cashflow_correction_records_when_it_was_corrected(monkeypatch):
    """Before: a local ``from datetime import datetime`` later in the function
    made ``datetime`` local, so the correction branch raised UnboundLocalError.
    (The branch runs only once derived values are allowed: KB-7/NS-1, D6.)"""
    from gotham.application.normalization import service as svc_mod
    from gotham.infrastructure.verification import sec_html_gate

    monkeypatch.setattr(sec_html_gate, "reject_unverified_value", lambda d: None)
    updates = []
    collection = SimpleNamespace(
        find_one=lambda q: {"_id": 1, "value": 100.0},
        update_one=lambda f, op: updates.append(op),
    )
    service = object.__new__(svc_mod.FinancialNormalizationService)
    monkeypatch.setattr(
        service,
        "_get_value_repo_by_form_type",
        lambda form: SimpleNamespace(collection=collection),
        raising=False,
    )
    service._create_normalized_cashflow_value_record(
        ObjectId(),
        SimpleNamespace(company_cik="0000000001", statement_type="cash_flow"),
        SimpleNamespace(form_type="10-Q", accession_number="0000000001-24-000001"),
        2024,
        2,
        250.0,
    )
    (op,) = updates
    assert op["$set"]["corrected_from"] == 100.0
    assert op["$set"]["corrected_at"] is not None


def test_earnings_cli_labels_every_provider(monkeypatch):
    """Before: ``LLM_PROVIDER=openai`` raised NameError (``OPENAI_MODEL``)."""
    from gotham.interface.cli import earnings as cli

    for provider in ("openai", "groq", "gemini", "deepseek", "ollama"):
        monkeypatch.setattr(cli, "LLM_PROVIDER", provider)
        label = cli._llm_label()
        assert label.startswith(provider + ":") and label != provider + ":"
