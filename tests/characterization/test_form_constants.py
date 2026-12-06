"""Characterization: form-type constants and annual-form checks (C11a, DUP-13).

The values each module used before C11 moved them to ``domain/forms.py`` and
``domain/periods/fiscal.py`` (D-63). Membership is all any caller does with
them, so equal sets (and the same order for the submissions tuple) mean the
same behaviour.
"""

from __future__ import annotations

import pytest

ANNUAL = {"10-K", "10-K/A", "20-F", "20-F/A"}
XBRL = {"10-K", "10-Q", "20-F", "10-K/A", "10-Q/A", "20-F/A"}
RELEASES = {"8-K", "6-K", "8-K/A", "6-K/A"}


def test_module_constants_keep_their_values():
    from gotham.application.normalization import quarterly, service
    from gotham.application.normalization.restatements import revision_tracker
    from gotham.application.reporting import run_report
    from gotham.infrastructure.sec import submissions
    from gotham.interface.workers import earnings_worker

    assert set(service._ANNUAL_FORM_TYPES) == ANNUAL
    assert set(quarterly._ANNUAL_FORM_TYPES) == ANNUAL
    assert set(run_report._OFFICIAL_XBRL_FORMS) == XBRL
    assert set(run_report._EARNINGS_FORMS) == RELEASES
    assert set(revision_tracker._PRELIMINARY_FORMS) == RELEASES
    assert set(earnings_worker._SUPPORTED_FORMS) == RELEASES
    assert tuple(submissions.DEFAULT_FINANCIAL_FORMS) == (
        "10-K",
        "10-K/A",
        "10-Q",
        "10-Q/A",
        "20-F",
        "20-F/A",
    )


@pytest.mark.parametrize(
    "form",
    ["10-K", " 10-k/a ", "20-F", "20-f/A", "10-Q", "10-KT", "8-K", "", None, "10-K405"],
)
def test_annual_form_checks_agree(form):
    from gotham.application.normalization import quarterly, service
    from gotham.domain.periods.fiscal import is_annual_form

    expected = str(form or "").strip().upper() in ANNUAL
    assert service._is_annual_form_type(form) is expected
    assert quarterly._is_annual_form_type(form) is expected
    assert is_annual_form(form) is expected
