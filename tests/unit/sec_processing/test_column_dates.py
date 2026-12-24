"""A line without a figure for the reported date does not take last year's (D-273)."""

from datetime import datetime

import pytest

from gotham.domain.statements.column_dates import column_date, is_other_date
from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor
from gotham.infrastructure.xbrl.parser_models import FinancialLineItem

NOW, BEFORE = "2020-01-01 00:00:00", "2019-01-01 00:00:00"
YEAR = f"2019-01-01 00:00:00 to {NOW}"


def _item(name, value, period, dims=()):
    return FinancialLineItem(
        concept_name=name,
        label=name,
        value=value,
        context_id="",
        unit_id=None,
        period=period,
        level=1,
        order=1.0,
        abstract=False,
        preferred_label_role=None,
        all_dimensional_facts=list(dims),
        children=[],
    )


def _dropped(statement, items):
    extractor = object.__new__(FlexibleXBRLExtractor)
    extractor.current_statement_type = statement
    root = _item("root", None, "")
    root.children = items
    extractor._drop_other_dates([root])
    return {i.concept_name for i in items if i.value is None}


def test_a_retired_tag_and_its_breakdown_are_left_out():
    dims = [{"period": BEFORE, "value": 1}, {"period": NOW, "value": 2}]
    lines = [_item(f"x:{n}", n + 1, NOW) for n in range(5)]
    lines.append(_item("us-gaap:PropertyPlantAndEquipmentNet", 24683, BEFORE))
    lines.append(_item("x:Split", 7, NOW, dims))
    assert _dropped("balance_sheet", lines) == {"us-gaap:PropertyPlantAndEquipmentNet"}
    assert lines[-1].all_dimensional_facts == [dims[1]]


def test_an_opening_cash_balance_stays():
    lines = [_item(f"x:{n}", n + 1, YEAR) for n in range(5)]
    lines.append(_item("x:CashAtBeginningOfPeriod", 9, BEFORE))
    lines.append(_item("x:Ended", 3, "2018-01-01 00:00:00 to 2019-01-01 00:00:00"))
    assert _dropped("cash_flow_statement", lines) == {"x:Ended"}


@pytest.mark.parametrize("ends", [[2019] * 4, [2019, 2019, 2019, 2018, 2018, 2018]])
def test_nothing_is_judged_without_a_clear_date(ends):
    assert column_date(datetime(y, 12, 31) for y in ends) is None


def test_a_few_days_are_the_same_column():
    assert not is_other_date(datetime(2019, 12, 28), datetime(2020, 1, 1))
    assert is_other_date(datetime(2019, 12, 31), datetime(2020, 4, 1))
