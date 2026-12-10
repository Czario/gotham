"""Live paths that dead tests used to cover (dead-code sweep, D-129).

Deleting dead code and the unused imports around it removed covered lines,
so these files' per-file floors would have dropped. These tests cover live
behavior instead of lowering any floor.
"""

from __future__ import annotations

from gotham.domain.concepts.row_identity import dimension_signature, normalize_axis
from gotham.domain.forms import parse_form_selection, parse_sec_filing_url
from gotham.infrastructure.observability.run_log_file import RunLogFile


def test_parse_sec_filing_url_viewer_link_and_bad_input():
    url = "https://www.sec.gov/cgi-bin/viewer?action=view&cik=320193&accession_number=0000320193-24-000123"
    assert parse_sec_filing_url(url) == {
        "cik": "0000320193",
        "accession_number": "0000320193-24-000123",
    }
    assert parse_sec_filing_url(None) is None  # type: ignore[arg-type]


def test_explicit_amendment_tokens_select_only_the_amendment():
    assert parse_form_selection("10-Q/A")["xbrl_forms"] == ["10-Q/A"]
    assert parse_form_selection("20-F/A")["xbrl_forms"] == ["20-F/A"]


def test_dimension_signature_member_shapes():
    assert normalize_axis("") == ""
    assert dimension_signature({"us-gaap:SegmentAxis": {"member": "a:XMember"}}) == (
        dimension_signature({"us-gaap:SegmentAxis": "a:XMember"})
    )
    assert dimension_signature(None, {"us-gaap:SegmentAxis": "not-a-mapping"}) == ""


def test_run_log_file_write_and_close(tmp_path):
    log = RunLogFile("AAPL", "req-1", log_dir=str(tmp_path))
    log.write("step one")
    log.write("beat", kind="heartbeat")
    log.close("done")
    files = list(tmp_path.rglob("*.log")) or list(tmp_path.rglob("*"))
    text = "".join(p.read_text() for p in files if p.is_file())
    assert "step one" in text and "run ended" in text and "done" in text
    assert "beat" not in text
    log.write("after close")  # no handle: ignored
    log.close()


def test_run_log_file_survives_an_unwritable_dir(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    log = RunLogFile("AAPL", None, log_dir=str(blocker / "sub"))
    log.write("ignored")
    log.close()


# ── filings XBRL tools ───────────────────────────────────────────────────────


def test_statement_classification_flags_missing_markers():
    from gotham.application.filings.tools.xbrl import (
        validate_statement_classification_logic as check,
    )

    other = [{"concept": "us-gaap:Other", "value": 1}]
    assert check("balance_sheet", other)["valid"] is False
    assert check("cashflow", other)["valid"] is False
    assert check("balance", [{"concept": "us-gaap:Assets", "value": 1}])["valid"]
    assert check("equity", other) == {
        "valid": True,
        "statement_type": "equity",
        "concept_count": 1,
    }


def test_execute_xbrl_extraction_wraps_the_processor():
    from gotham.application.filings.tools.xbrl import execute_xbrl_extraction

    class Proc:
        def __init__(self, result=None, error=None):
            self.result, self.error, self.calls = result, error, []

        def process_filing(self, filing, cik, company):
            self.calls.append((filing, cik, company))
            if self.error:
                raise self.error
            return self.result

    ok = Proc({"statements": {"income": {}}})
    assert execute_xbrl_extraction({"a": 1}, "1", financial_processor=ok) == {
        "statements": {"income": {}}
    }
    assert ok.calls == [({"a": 1}, "1", {})]
    assert execute_xbrl_extraction({}, "1", financial_processor=Proc()) == {
        "statements": {}
    }
    boom = Proc(error=RuntimeError("bad xbrl"))
    assert execute_xbrl_extraction({}, "1", financial_processor=boom) == {
        "error": "bad xbrl",
        "statements": {},
    }


# ── fiscal periods ───────────────────────────────────────────────────────────


def test_period_string_parsers_edge_cases():
    from datetime import datetime

    from gotham.domain.periods.fiscal import PeriodParser as P

    assert P.extract_start_date_from_period_string("2024-01-01 to 2024-03-31") == (
        datetime(2024, 1, 1)
    )
    assert P.extract_start_date_from_period_string("bad to 2024-03-31") is None
    assert P.extract_end_date_from_period_string("2024-03-31") == datetime(2024, 3, 31)
    assert P.extract_end_date_from_period_string("x to 2024-03-31 00:00:00") == (
        datetime(2024, 3, 31)
    )
    assert P.extract_end_date_from_period_string("") is None
    assert P.extract_end_date_from_period_string("not a date") is None


def test_quarter_tolerance_and_xbrl_fiscal_period():
    from gotham.domain.periods.fiscal import FiscalYearCalculator as F
    from gotham.domain.periods.fiscal import PeriodConfig, PeriodMatcher as M

    assert F.extract_quarter_from_xbrl_fiscal_period(" q3 ") == 3
    assert F.extract_quarter_from_xbrl_fiscal_period("FY") is None
    assert F.extract_quarter_from_xbrl_fiscal_period("") is None
    assert M.get_duration_tolerance_for_form("10-K") == (
        PeriodConfig.ANNUAL_DURATION_TOLERANCE
    )
    assert M.get_duration_tolerance_for_form("8-K") == (
        PeriodConfig.QUARTERLY_STRICT_TOLERANCE
    )
    assert M.reject_non_quarterly_period(6.0, "10-Q") is True
    assert M.reject_non_quarterly_period(6.0, "10-K") is False


def test_fiscal_year_convention_from_anchors_facts_and_one_filing():
    from datetime import datetime

    from gotham.domain.periods.fiscal import FiscalYearCalculator as F

    # Chewy-style (START-year naming): FY ending 2025-02-02 is called 2024.
    start = [("2025-02-02", 2024), (datetime(2024, 1, 28), 2023), ("bad", 2020)]
    end = [("2025-01-31", 2025), ("2024-01-31", 2024)]
    assert F.determine_fiscal_year_convention(start, "0131") == "start"
    assert F.determine_fiscal_year_convention(end, "0131") == "end"
    assert F.determine_fiscal_year_convention([("2024-12-31", 2024)], "1231") is None
    assert F.determine_fiscal_year_convention([(None, 2024)], "0131") is None
    assert F.determine_fiscal_year_convention([], "0131") is None

    def facts(fy, end="2025-01-31"):
        row = {"form": "10-K", "fp": "FY", "end": end, "fy": fy}
        return {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [row]}}}}}

    assert F.detect_convention_from_company_facts(facts(2025)) == "end"
    assert F.detect_convention_from_company_facts(facts(2024)) == "start"
    assert F.detect_convention_from_company_facts(facts(2025, "2025-12-31")) is None
    assert F.detect_convention_from_company_facts(facts(2025, "xx")) is None
    assert F.detect_convention_from_company_facts({}) is None
    assert F.detect_convention_from_company_facts({"facts": 1}) is None

    assert F.deduce_convention_from_filing(datetime(2025, 2, 2), "0131", 2024) in (
        "start",
        None,
    )
    assert F.deduce_convention_from_filing(None, "0131", 2024) is None


# ── XBRL statement processor helpers ─────────────────────────────────────────


def _processor():
    from gotham.infrastructure.xbrl.statement_processor import (
        EnhancedFinancialStatementProcessor,
    )

    return object.__new__(EnhancedFinancialStatementProcessor)


def test_processor_keeps_the_latest_instant_and_unique_facts():
    p = _processor()
    facts = [
        {"period": "2023-12-31", "v": 1},
        {"period": "2024-12-31", "v": 2},
        {"period": "garbage", "v": 3},
    ]
    assert p._filter_to_latest_instant_period(facts) == [facts[1]]
    assert p._filter_to_latest_instant_period([]) == []
    assert p._filter_to_latest_instant_period([{"period": "x"}]) == [{"period": "x"}]

    a = {"concept_name": "R", "period": "2024", "dimensions": {"Ax": "M"}}
    b = {"concept_name": "R", "period": "2024", "dimensions": {}}
    c = {"concept_name": "R", "period": "2023", "dimension_count": 0}
    assert p._combine_and_deduplicate_facts([a, dict(a), b, c]) == [a, b, c]
    assert p._combine_and_deduplicate_facts([]) == []


def test_processor_scores_sec_files_and_builds_fallbacks(monkeypatch):
    p = _processor()
    assert p._score_sec_file("aapl-20240928_lab.xml") == 0
    assert p._score_sec_file("aapl-20240928_htm.xml") == 115
    assert p._score_sec_file("instance.xml") == 100
    assert p._score_sec_file("0000320193-24-000123.txt") == 50
    assert p._score_sec_file("readme.pdf") == 0
    import gotham.infrastructure.sec.ticker_resolver as resolver

    monkeypatch.setattr(
        resolver, "resolve_cik", lambda cik: {"0000123456": "ABCD"}.get(cik)
    )
    assert p._get_ticker_for_cik("0000123456") == "abcd"
    assert p._get_ticker_for_cik("1") is None
    assert p._construct_fallback_url("https://x/", "0001-24-000001") == (
        "https://x/0001-24-000001.txt"
    )


def test_processor_skips_structural_concepts_only():
    skip = _processor()._should_skip_irrelevant_concept
    assert skip("dei:EntityRegistrantName", False)
    assert skip("us-gaap:IncomeStatementAbstract", False)
    assert skip("us-gaap:StatementBusinessSegmentsAxis", False)
    assert not skip("us-gaap:Revenues", False)
    assert skip("us-gaap:AssetsAbstract", True)
    assert skip("us-gaap:SegmentDomain", True)
    assert skip("us-gaap:ProductMember", True)
    assert not skip("us-gaap:ProductMember", True, has_dimensional_data=True)
    assert not skip("us-gaap:SomeGroup", True)


# ── dimensional context filter ───────────────────────────────────────────────


def test_dimensional_context_filter_rules():
    from gotham.infrastructure.xbrl.dimensional_context_filters import (
        DimensionalContextFilter as F,
    )

    excl = F.should_exclude_dimensional_fact
    assert excl({"dimensions": {"x:Axis": "srt:ScenarioForecastMember"}})
    assert excl({"dimensions": {"srt:StatementScenarioAxis": "x:M"}})
    assert excl(
        {"dimension_details": {"d": {"axis_qname": "srt:StatementScenarioAxis"}}}
    )
    assert excl({"dimension_details": {"d": {"member_qname": "us-gaap:BudgetMember"}}})
    assert excl({"dimension_details": {"d": {"member_label": "Forecast [Member]"}}})
    assert not excl({"dimension_details": {"d": "not-a-dict"}})
    assert not excl({"dimensions": {"us-gaap:SegmentAxis": "x:ProductMember"}})
    assert not excl({})

    main = F.should_exclude_main_fact
    assert main({"dimensions": [{"member": "us-gaap:ProFormaMember", "axis": "a"}]})
    assert main({"dimensions": [{"member": "x:ForecastMember", "axis": "a"}]})
    assert main({"dimensions": [{"member": "x:M", "axis": "x:ScenarioAxis"}]})
    assert not main({"dimensions": [{"member": "x:ProductMember", "axis": "x:A"}]})
    assert not main({"dimensions": {}})

    keep = {"dimensions": {"us-gaap:SegmentAxis": "x:ProductMember"}}
    drop = {"dimensions": {"x:Axis": "us-gaap:RestatementMember"}}
    assert F.filter_dimensional_facts([keep, drop]) == [keep]
    assert F.filter_dimensional_facts([]) == []


# ── revision revision tracker helpers ─────────────────────────────────────


def test_decimals_step_and_sign_artifacts():
    from gotham.application.normalization.revisions import revision_tracker as rt

    assert rt._parse_decimals_step(None) is None
    assert rt._parse_decimals_step("INF") == 0.0
    assert rt._parse_decimals_step("abc") is None
    assert rt._parse_decimals_step("-6") == 0.55 * 10**6
    assert rt._parse_decimals_step(2) == 0.55 * 10**-2

    art = rt._is_sign_artifact
    assert not art(1.0, -1.0)  # not comparative: never an artifact
    assert not art(None, 1.0, is_comparative=True)
    assert not art("x", 1.0, is_comparative=True)
    assert not art(0.0, 1.0, is_comparative=True)
    assert art(-5477.0, 5477.0, is_comparative=True)
    # a split-adjusted per-share value is a revision, not an artifact (D-153)
    assert not art(18.27, 0.9135, only_if_revised=True)
    assert not art(10.0, 13.0, is_comparative=True)


# ── SEC URL detector ─────────────────────────────────────────────────────────


def test_url_detector_parses_directory_links():
    from gotham.infrastructure.sec.url_detector import SECURLDetector

    d = object.__new__(SECURLDetector)
    html = (
        '<a href="../">up</a><a href="/">root</a>'
        '<a href="/Archives/edgar/data/1/0001/aapl-20240928.htm">x</a>'
        "<a href='./aapl-20240928_htm.xml'>y</a>"
        '<a href="R1.htm">z</a><a href="/other/abs.htm">w</a>'
    )
    assert d._parse_file_links(html) == [
        "aapl-20240928.htm",
        "aapl-20240928_htm.xml",
        "R1.htm",
    ]


# ── earnings value store helpers ─────────────────────────────────────────────


def test_earnings_collections_by_period_type():
    from types import SimpleNamespace

    import pytest

    from gotham.infrastructure.storage.mongo import earnings_values as ev

    annual = SimpleNamespace(period_type="annual")
    quarterly = SimpleNamespace(period_type="quarterly")
    assert ev._concepts_collection(annual) == "normalized_concepts_annual"
    assert ev._values_collection(quarterly) == "concept_values_quarterly"
    assert ev._values_collection(annual) == "concept_values_annual"
    for fn in (ev._concepts_collection, ev._values_collection):
        with pytest.raises(ValueError, match="Unsupported period_type"):
            fn(SimpleNamespace(period_type="ytd"))
