#!/usr/bin/env python3
"""
Improved period selection utilities to ensure primary periods are selected
"""

import pandas as pd
from gotham.domain.periods.fiscal import PeriodClassifier, is_annual_form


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
