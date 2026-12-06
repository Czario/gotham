#!/usr/bin/env python3
"""
Improved period selection utilities to ensure primary periods are selected
"""

import pandas as pd
from typing import List, Optional
from gotham.domain.periods.fiscal import PeriodClassifier, is_annual_form


def select_primary_period_for_filing(
    date_columns: List[str], form_type: str, df: Optional[pd.DataFrame] = None
) -> Optional[str]:
    """
    Select the primary period column based on filing type.

    For quarterly filings (10-Q): Select "Three Months Ended" over cumulative periods
    For annual filings (10-K): Select "Twelve Months Ended" or annual periods

    Args:
        date_columns: List of available date columns from the financial statement
        form_type: Type of SEC form ('10-Q', '10-K', etc.)
        df: Optional dataframe for additional analysis

    Returns:
        Best date column for the filing type, or None if no columns available
    """

    if not date_columns:
        return None

    # Score each period column based on filing type and period characteristics
    period_scores = {}

    for col in date_columns:
        score = 0
        col_lower = col.lower()

        # Base score based on position (Edgar tools generally orders by relevance)
        position_score = len(date_columns) - date_columns.index(col)
        score += position_score

        if form_type == "10-Q":
            # STRICT MODE: For quarterly filings (10-Q), ONLY accept quarterly periods
            if _is_quarterly_period(col_lower):
                score += 1000  # Massive bonus for quarterly periods
            elif _is_cumulative_period(col_lower):
                # STRICT: Completely reject cumulative periods for quarterly filings
                score = -10000  # Massive penalty to ensure rejection
            else:
                # Any other period type gets heavily penalized for quarterly filings
                score -= 5000

        elif is_annual_form(form_type):
            # For annual filings (10-K/20-F), prefer annual periods
            if _is_annual_period(col_lower):
                score += 100
            elif _is_quarterly_period(col_lower):
                # For 10-K, quarterly periods are less desirable
                score -= 50

        # Additional data quality checks if dataframe is provided
        if df is not None:
            data_quality_score = _assess_data_quality(col, df)
            score += data_quality_score

        period_scores[col] = score

    # Return the highest scoring period
    if period_scores:
        best_period = max(period_scores.items(), key=lambda x: x[1])
        return best_period[0]

    # Fallback to first column
    return date_columns[0]


# Label classification is PeriodClassifier's (C11d, D-65); these names stay
# for the callers below and take an already-lowercased label.
_is_quarterly_period = PeriodClassifier.is_quarterly_period
_is_cumulative_period = PeriodClassifier.is_cumulative_period
_is_annual_period = PeriodClassifier.is_annual_period
_get_cumulative_penalty = PeriodClassifier.get_cumulative_penalty


def _assess_data_quality(col: str, df: pd.DataFrame) -> int:
    """Assess data quality of a period column"""
    score = 0

    # Check if column has data
    non_null_count = df[col].notna().sum()
    if non_null_count > 0:
        score += 10

        # Check if data looks reasonable (not all zeros)
        numeric_data = pd.to_numeric(df[col], errors="coerce").dropna()
        if len(numeric_data) > 0:
            non_zero_count = (numeric_data != 0).sum()
            if non_zero_count > 0:
                score += 5

    return score


def get_period_type_description(col_name: str) -> str:
    """Get a human-readable description of what period type a column represents"""
    return PeriodClassifier.get_period_type_description(col_name)


def validate_period_selection(selected_period: str, form_type: str) -> tuple[bool, str]:
    """
    STRICT VALIDATION: Ensure the selected period is appropriate for the filing type

    Returns:
        (is_valid, warning_message)
    """

    if not selected_period:
        return False, "No period selected"

    col_lower = selected_period.lower()

    if form_type == "10-Q":
        # STRICT MODE: Absolutely reject any non-quarterly periods for 10-Q
        if _is_cumulative_period(col_lower):
            period_desc = get_period_type_description(selected_period)
            return (
                False,
                f"STRICT REJECTION: {period_desc} for quarterly filing - MUST use exactly 3-month period",
            )
        elif not _is_quarterly_period(col_lower):
            return (
                False,
                f"STRICT REJECTION: Non-quarterly period for 10-Q filing - MUST use exactly 3-month period",
            )

    elif is_annual_form(form_type):
        if _is_quarterly_period(col_lower) and not _is_annual_period(col_lower):
            return (
                False,
                f"WARNING: Selected quarterly period for annual filing - should use 12-month period",
            )

    return True, "Period selection is appropriate"
