"""A long-lived worker must not reuse concept ids of data deleted since."""

from unittest.mock import Mock

from bson import ObjectId

from gotham.application.normalization.service import FinancialNormalizationService
from gotham.infrastructure.config.normalization import AppConfig

TAG = "us-gaap:Revenues"


def _service(mocker):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection"
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    return FinancialNormalizationService(config)


def _resolve(service):
    return service._get_or_create_concept(
        cik="0001234567",
        statement_type="income",
        item={"concept": TAG, "label": "Revenue"},
        form_type="10-K",
    )


def test_a_deleted_concept_is_looked_up_and_created_again_after_the_reset(mocker):
    service = _service(mocker)
    first_id, second_id = ObjectId(), ObjectId()
    repo = Mock()
    repo.find_existing.return_value = {"_id": first_id, "concept": TAG}
    mocker.patch.object(service, "_get_concept_repo_by_form_type", return_value=repo)

    assert _resolve(service) == first_id  # first load: the concept exists

    # the company's data is deleted in the database; nothing tells this process
    repo.find_existing.return_value = None
    mocker.patch.object(service, "_create_concept", return_value=second_id)

    # without a reset the stale id is reused and nothing is created
    assert _resolve(service) == first_id
    service._create_concept.assert_not_called()

    service.reset_caches()
    assert _resolve(service) == second_id  # looked up again, created again
    service._create_concept.assert_called_once()


def test_reset_clears_period_dates_and_the_tracker_cache(mocker):
    service = _service(mocker)
    service.concept_cache[("k", "10-K", None)] = ObjectId()
    service.quarterly_service._canonical_period_date_cache[
        ("c", "income", 2024, "Q1")
    ] = "2024-03-31"
    service.db_tracker._cache_valid = True
    service.reset_caches()
    assert service.concept_cache == {}
    assert service.quarterly_service._canonical_period_date_cache == {}
    assert service.db_tracker._cache_valid is False
