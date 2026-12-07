"""KB-24 (D-116): references to names that do not exist.

Each was frozen in ``ruff-baseline.toml`` (F821/F823) and raised ``NameError``
/ ``UnboundLocalError`` when its branch ran. The runnable ones are pinned
here; the unreachable ones (code after a ``return``) were deleted, and the
F821/F823 entries left the baseline, so ruff now fails on a new one.
"""

from __future__ import annotations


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


def test_earnings_cli_labels_every_provider(monkeypatch):
    """Before: ``LLM_PROVIDER=openai`` raised NameError (``OPENAI_MODEL``)."""
    from gotham.interface.cli import earnings as cli

    for provider in ("openai", "groq", "gemini", "deepseek", "ollama"):
        monkeypatch.setattr(cli, "LLM_PROVIDER", provider)
        label = cli._llm_label()
        assert label.startswith(provider + ":") and label != provider + ":"
