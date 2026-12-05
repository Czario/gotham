"""
Financial Data Normalization Service

A comprehensive service for normalizing financial statement data from SEC filings
into a structured MongoDB database format with proper hierarchy and period management.
"""

__version__ = "0.2.0"
__author__ = "TrueGrids"

from typing import TYPE_CHECKING

from gotham.infrastructure.config.normalization import AppConfig

if TYPE_CHECKING:
    from gotham.application.normalization.service import FinancialNormalizationService

__all__ = ["AppConfig", "FinancialNormalizationService"]


def __getattr__(name: str):
    if name == "FinancialNormalizationService":
        from gotham.application.normalization.service import (
            FinancialNormalizationService,
        )

        return FinancialNormalizationService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
