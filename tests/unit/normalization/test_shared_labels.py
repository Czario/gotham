"""Lines that share a label are different concepts and are never merged."""

from __future__ import annotations

from gotham.domain.concepts.labels import shared_labels
from tests.unit.normalization.test_concept_label_fallback import _repo


def test_labels_used_by_two_concepts_are_shared():
    items = [
        {"concept": "us-gaap:MarketableSecuritiesCurrent", "label": "Securities"},
        {"concept": "us-gaap:MarketableSecuritiesNoncurrent", "label": "securities "},
        {"concept": "us-gaap:Revenues", "label": "Net sales"},
        {"concept": "us-gaap:Revenues", "label": "Net sales"},
        {"concept": "us-gaap:NoLabel"},
    ]
    assert shared_labels(items) == {"securities"}


def test_a_catch_all_label_never_matches_another_tag():
    for label in ("Other", "Other, net"):
        repo, _ = _repo([{"label": label, "path": "001"}])
        assert repo.find_existing("1", "cashflow", "us-gaap:X", label=label) is None
