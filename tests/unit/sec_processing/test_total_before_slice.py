"""A newer slice does not replace the older total of a line (D-276)."""

from datetime import datetime
from types import SimpleNamespace

from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor


def _fact(value, year, dims=None):
    context = SimpleNamespace(
        period=object(),
        isInstantPeriod=True,
        isStartEndPeriod=False,
        instantDatetime=datetime(year, 1, 1),
        endDatetime=datetime(year, 1, 1),
        qnameDims=dims or {},
    )
    return SimpleNamespace(
        context=context, contextID=str(value), xValue=value, qname="us-gaap:Gross"
    )


def _best(*facts):
    extractor = object.__new__(FlexibleXBRLExtractor)
    extractor.company_info = {}
    extractor.current_statement_type = "balance_sheet"
    extractor.filing_form_type = "10-K"
    return extractor._select_best_primary_fact(list(facts)).xValue


SLICE = {"x:TypeAxis": SimpleNamespace(memberQname="x:LeasedMember")}


def test_the_total_wins_over_a_newer_slice():
    assert _best(_fact(1097, 2020, SLICE), _fact(31573, 2019)) == 31573


def test_the_newest_total_wins():
    assert _best(_fact(5, 2019), _fact(7, 2020), _fact(1, 2020, SLICE)) == 7


def test_slices_stand_in_when_there_is_no_total():
    assert _best(_fact(1, 2019, SLICE), _fact(2, 2020, SLICE)) == 2
