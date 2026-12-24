"""A filing whose file list the SEC did not give is not a filing without XBRL (D-341)."""

from types import SimpleNamespace

import pytest

from gotham.infrastructure.sec.url_detector import SECURLDetector
from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor

ACCESSION = "0001045810-16-000300"
FOLDER = "https://www.sec.gov/Archives/edgar/data/1045810/000104581016000300/"
LISTING = '<a href="page.htm">x</a>'
INSTANCE = '<a href="nvda-20160731.xml">x</a>'


def _detector(folder, index=200):
    """The SEC answers the folder and the index of filings with these statuses."""

    def answer(url, **_):
        status, text = (index, "") if "submissions" in url else folder
        if status is None:
            raise TimeoutError(url)
        return SimpleNamespace(status_code=status, text=text, json=lambda: {})

    detector = SECURLDetector(user_agent="tests")
    detector.session = SimpleNamespace(get=answer, head=answer)
    return detector


def _extract(detector):
    extractor = FlexibleXBRLExtractor(enable_enhanced_dimensions=False)
    extractor.url_detector = detector
    extractor.filing_date = "2016-08-23"
    return extractor.extract_financial_statements(f"{FOLDER}{ACCESSION}.txt")


@pytest.mark.parametrize("folder", [(None, ""), (403, ""), (503, "")])
def test_a_folder_the_sec_does_not_show_is_tried_again_later(folder):
    result = _extract(_detector(folder))
    assert result.get("xbrl_unreachable") is True
    assert "no_xbrl_available" not in result


def test_an_index_that_does_not_answer_leaves_the_amendment_unknown():
    assert _extract(_detector((200, LISTING), index=None))["xbrl_unreachable"] is True


@pytest.mark.parametrize("folder", [(200, LISTING), (404, "")])
def test_a_filing_without_xbrl_is_still_known_as_one(folder):
    result = _extract(_detector(folder))
    assert result.get("no_xbrl_available") is True
    assert "xbrl_unreachable" not in result


@pytest.mark.parametrize("date", ["2016-08-23", "2021-08-23"])
def test_the_folder_is_read_even_when_a_quick_look_at_it_fails(date):
    detector = _detector((200, INSTANCE))
    detector._check_url_exists = lambda url: False
    urls = detector.detect_filing_urls("0001045810", ACCESSION, date)
    assert urls["xbrl_url"] == f"{FOLDER}nvda-20160731.xml"
    assert detector.unread is False
