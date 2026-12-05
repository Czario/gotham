"""Unit tests for ``gotham.infrastructure.xbrl.transformers`` and ``run_all``."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

from gotham.infrastructure.xbrl.transformers import (
    BusinessDateValidator,
    CurrentPeriodFilter,
    DimensionalDataCleaner,
    EnhancedFinancialDataTransformer,
    UnitStandardizer,
)
from gotham.interface.workers import run_all


def test_unit_standardizer() -> None:
    assert UnitStandardizer.standardize_units("", "USD") == (0.0, "USD")
    assert UnitStandardizer.standardize_units("bad", "USD") == (0.0, "USD")
    assert UnitStandardizer.standardize_units(100, "") == (100.0, "USD")
    assert UnitStandardizer.standardize_units("250", "$") == (250.0, "USD")
    assert UnitStandardizer.standardize_units(50, "SHARES") == (50.0, "shares")
    assert UnitStandardizer.standardize_units(12.5, "eur") == (12.5, "EUR")


def test_current_period_filter() -> None:
    assert CurrentPeriodFilter.filter_dimensional_facts_to_current_period([], "x") == []
    facts = [
        {"period": "2024-01-01 to 2024-03-31", "value": 10},
        {"period": "2023-01-01 to 2023-03-31", "value": 9},
        {"period": "unparseable", "value": 5},
    ]
    kept = CurrentPeriodFilter.filter_dimensional_facts_to_current_period(
        facts, "2024-01-01 to 2024-03-31"
    )
    assert [f["value"] for f in kept] == [10, 5]

    items = [
        {
            "period": "2025-01-01 to 2025-03-31",
            "dimensional_facts": [
                {"period": "2025-01-01 to 2025-03-31", "value": 1},
                {"period": "2023-01-01 to 2023-03-31", "value": 2},
            ],
        },
        {"period": "2023-01-01 to 2023-03-31", "dimensional_facts": []},
    ]
    filtered = CurrentPeriodFilter.remove_prior_period_facts(items, current_year=2025)
    assert len(filtered) == 1
    assert [f["value"] for f in filtered[0]["dimensional_facts"]] == [1]


def test_dimensional_data_cleaner() -> None:
    assert DimensionalDataCleaner.clean_dimensional_facts([]) == []
    raw = [
        {"value": 0, "dimensions": {"A": "B"}},
        {"value": 100, "dimensions": {}, "dimension_details": {}},
        {
            "concept_name": "us-gaap:Revenues",
            "value": 500,
            "dimensions": {"Segment": "Cloud"},
            "context_id": "ctx1",
            "fact_id": "f1",
            "decimals": "-6",
        },
    ]
    cleaned = DimensionalDataCleaner.clean_dimensional_facts(raw)
    assert len(cleaned) == 1
    assert cleaned[0]["concept_name"] == "us-gaap:Revenues"
    assert cleaned[0]["context_id"] == "ctx1"
    assert cleaned[0]["fact_id"] == "f1"


def test_business_date_validator() -> None:
    assert BusinessDateValidator.is_valid_business_date(datetime(2024, 9, 30)) is True
    assert BusinessDateValidator.is_valid_business_date(datetime(1800, 1, 1)) is False
    assert (
        BusinessDateValidator.validate_period_dates(
            datetime(2024, 1, 1), datetime(2024, 12, 31)
        )
        is True
    )
    assert (
        BusinessDateValidator.validate_period_dates(
            datetime(2024, 12, 31), datetime(2024, 1, 1)
        )
        is False
    )
    assert (
        BusinessDateValidator.validate_period_dates(
            datetime(2020, 1, 1), datetime(2024, 1, 1)
        )
        is False
    )


def test_enhanced_transformer_pipeline() -> None:
    tx = EnhancedFinancialDataTransformer()
    assert tx.transform_financial_statement_data([], {}) == []
    rows = [
        {
            "concept_name": "us-gaap:Revenues",
            "value": 1000,
            "unit": "$",
            "period": "2024-01-01 to 2024-12-31",
            "dimensional_facts": [
                {
                    "concept_name": "us-gaap:Revenues",
                    "value": 600,
                    "period": "2024-01-01 to 2024-12-31",
                    "dimensions": {"Geo": "US"},
                },
                {
                    "concept_name": "us-gaap:Revenues",
                    "value": 500,
                    "period": "2022-01-01 to 2022-12-31",
                    "dimensions": {"Geo": "US"},
                },
            ],
        }
    ]
    out = tx.transform_financial_statement_data(
        rows,
        {"period": "2024-01-01 to 2024-12-31", "fiscal_year": 2024},
        statement_type="income",
    )
    assert len(out) == 1
    assert len(out[0]["dimensional_facts"]) == 1


def test_run_all_clear_queues_on_start_handles_redis_errors(monkeypatch) -> None:
    monkeypatch.setenv("CLEAR_QUEUES_ON_START", "0")
    run_all._clear_queues_on_start(["sec:filings:10kq"])

    monkeypatch.setenv("CLEAR_QUEUES_ON_START", "1")
    fake_client = MagicMock()
    fake_client.llen.return_value = 2
    fake_client.delete.return_value = 1
    with patch("redis.Redis.from_url", return_value=fake_client):
        run_all._clear_queues_on_start(["sec:filings:10kq"])
    fake_client.delete.assert_called_once_with("sec:filings:10kq")

    with patch("redis.Redis.from_url", side_effect=RuntimeError("no redis")):
        run_all._clear_queues_on_start(["sec:filings:10kq"])
