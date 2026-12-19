"""The batch sync of ``FinancialNormalizationService``: company copy, statement
processing through the tracker, and accession-number backfill."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import mongomock
import pytest

from gotham.application.normalization.service import FinancialNormalizationService

CIK = "0000000001"


@pytest.fixture
def service(mocker):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    svc = FinancialNormalizationService(SimpleNamespace(database=MagicMock()))
    db = mongomock.MongoClient()["d"]
    svc.annual_value_repo = SimpleNamespace(collection=db["annual"])
    svc.quarterly_value_repo = SimpleNamespace(collection=db["quarterly"])
    return svc


def test_unknown_form_types_default_to_the_annual_repositories(service):
    assert service._get_value_repo_by_form_type("8-K") is service.annual_value_repo
    assert service._get_concept_repo_by_form_type("8-K") is service.annual_concept_repo
    assert service._get_value_repo_by_form_type("10-Q") is service.quarterly_value_repo
