"""The reader stores a filing under the year its neighbours give it (D-307)."""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from gotham.domain.periods.stated_year import StatedPeriod
from gotham.infrastructure.xbrl import statement_processor as reader


@pytest.mark.parametrize(("neighbours", "stored"), [(True, 2021), (False, 2020)])
def test_last_years_label_is_not_stored(neighbours: bool, stored: int) -> None:
    ends = {2018: date(2017, 4, 30), 2019: date(2018, 4, 29), 2020: date(2019, 4, 28)}
    periods = tuple(StatedPeriod(str(y), y, "Q1", e) for y, e in ends.items())
    data: dict[str, Any] = {
        "statements": {"income_statement": [{}]},
        "filing_info": {
            "primary_period_info": {"fiscal_year": 2020, "fiscal_period": "Q1"}
        },
    }
    extractor = MagicMock()
    extractor.return_value.__enter__.return_value.extract_financial_statements = (
        lambda _url: data
    )
    processor = reader.EnhancedFinancialStatementProcessor()
    with (
        patch.object(reader, "FlexibleXBRLExtractor", extractor),
        patch.object(
            reader, "_periods_stated_by", lambda _cik: periods if neighbours else ()
        ),
        patch.object(
            processor, "_convert_arelle_data_to_result", lambda *args: args[3]
        ),
    ):
        period = processor.process_filing(
            {"accessionNumber": "x", "form": "10-Q", "reportDate": "2020-04-26"},
            "0001045810",
            {"fiscal_year_end_code": "0131", "fiscal_year_convention": "end"},
            "https://example.test/x.xml",
        )
    assert period is not None
    assert (period["fiscal_year"], period["quarter"]) == (stored, 1)
    primary = data["filing_info"]["primary_period_info"]
    assert primary["fiscal_year"] == stored
