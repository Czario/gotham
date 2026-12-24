"""Statements written by the real service: rows, line ids and reported names (D-236, D-237)."""

from datetime import datetime, timezone
from unittest.mock import Mock

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.statements.models import StatementBundle
from gotham.infrastructure.config.normalization import AppConfig
from gotham.infrastructure.verification.sec_html_gate import (
    SignVerificationError,
    UnavailableHtmlVerifier,
)
from tests.support.fake_verifier import VerifyEverything

CIK = "0000000042"
PAYABLE = "us-gaap:AccountsPayableCurrent"
TRADE = "us-gaap:AccountsPayableTradeCurrent"


@pytest.fixture
def db():
    return mongomock.MongoClient()["t"]


@pytest.fixture
def service(mocker, db):
    mocker.patch(
        "gotham.infrastructure.storage.mongo.normalization_repos.DatabaseConnection",
        return_value=Mock(target_db=db),
    )
    config = Mock(spec=AppConfig)
    config.database = Mock()
    built = FinancialNormalizationService(config)
    built._ensure_company_in_target_from_dict = Mock()
    return built


def _bundle(year, lines, *, statement="balancesheet", quarter=None):
    """``lines``: ``{tag: (label, figure, the year before's figure)}``."""
    end = f"{year}-12-31" if quarter is None else f"{year}-0{3 * quarter}-30"

    def period(y):
        rp = {"fiscal_year": y, "period_date": end.replace(str(year), str(y))}
        return rp if quarter is None else {**rp, "quarter": quarter}

    form = "10-K" if quarter is None else "10-Q"
    ytd = statement == "cashflow" and quarter in (2, 3)
    return StatementBundle(
        company_cik=CIK,
        statement_type=statement,
        form_type=form,
        accession_number=f"acc-{year}-{quarter}",
        filing_date=f"{year + 1}-02-01" if quarter is None else end,
        reporting_period=period(year),
        created_at=datetime.now(timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=[
            {
                "concept": tag,
                "label": label,
                "value": float(now),
                "unit": "USD",
                "period": end,
                "path": f"00{n}",
                "order_key": "a",
                "abstract": False,
            }
            for n, (tag, (label, now, _)) in enumerate(lines.items(), 1)
        ],
        company_doc={"cik": CIK},
        comparative_periods=[
            {
                "target_form_type": form,
                "period_kind": f"ytd_{3 * (quarter or 0)}m"
                if ytd
                else ("annual" if quarter is None else "quarterly"),
                "reporting_period": period(year - 1),
                "concepts": [
                    {"concept": tag, "label": label, "value": float(before)}
                    for tag, (label, _, before) in lines.items()
                    if before is not None
                ],
                "dimensional_facts": [],
            }
        ],
    )


def _load(service, *args, **kwargs):
    assert service.persist_statement_bundle(
        _bundle(*args, **kwargs), verifier=VerifyEverything()
    )
    assert service.last_write_failures == []


def _series(db, cadence="annual"):
    """``{line_id: {year: value}}`` as charts read it."""
    series = {}
    for row in db[f"normalized_concepts_{cadence}"].find({}):
        series[row["line_id"]] = {
            v["reporting_period"]["fiscal_year"]: v["value"]
            for v in db[f"concept_values_{cadence}"].find({"concept_id": row["_id"]})
        }
    return series


def _load_tag_swap(service):
    _load(service, 2022, {PAYABLE: ("Accounts payable", 50, None)})
    _load(
        service,
        2023,
        {
            PAYABLE: ("Accounts payable and accrued liabilities", 90, 80),
            TRADE: ("Trade accounts payable", 55, 50),
        },
    )


def test_a_tag_that_moves_to_another_line_does_not_mix_two_series(service, db):
    _load_tag_swap(service)

    rows = {r["concept"]: r for r in db["normalized_concepts_annual"].find({})}
    series = _series(db)
    assert set(rows) == {PAYABLE, TRADE}
    assert series[rows[TRADE]["line_id"]] == {2022: 50, 2023: 55}
    assert series[rows[PAYABLE]["line_id"]][2023] == 90


def test_line_ids_are_the_same_after_the_stock_is_deleted_and_loaded_again(service, db):
    _load_tag_swap(service)
    before = _series(db)
    for name in ("normalized_concepts_annual", "concept_values_annual"):
        db[name].delete_many({"cik": CIK})
    service.reset_caches()

    _load_tag_swap(service)

    assert _series(db) == before
    assert db["company_lines"].count_documents({"cik": CIK}) == 2


def test_a_quarterly_row_shares_the_line_of_the_annual_row(service, db):
    _load(service, 2022, {PAYABLE: ("Accounts payable", 50, None)})
    _load(service, 2023, {PAYABLE: ("Accounts payable", 52, 50)}, quarter=1)

    assert list(_series(db)) == list(_series(db, "quarterly"))


def test_a_value_keeps_the_name_and_unit_it_was_reported_with(service, db):
    _load_tag_swap(service)

    trade = db["normalized_concepts_annual"].find_one({"concept": TRADE})
    values = {
        v["reporting_period"]["fiscal_year"]: v
        for v in db["concept_values_annual"].find({"concept_id": trade["_id"]})
    }
    assert values[2022]["reported_concept"] == PAYABLE
    assert values[2022]["as_reported"]["reported_label"] == "Accounts payable"
    assert (values[2022]["unit"], values[2022]["currency"]) == ("currency", "USD")
    assert values[2023]["reported_concept"] == TRADE


def test_a_later_name_for_an_unchanged_figure_is_recorded_and_is_no_revision(
    service, db
):
    _load_tag_swap(service)

    trade = db["normalized_concepts_annual"].find_one({"concept": TRADE})
    old = db["concept_values_annual"].find_one(
        {"concept_id": trade["_id"], "reporting_period.fiscal_year": 2022}
    )
    assert [c["reported_concept"] for c in old["concept_changes"]] == [TRADE]
    assert old["concept_changes"][0]["accession_number"] == "acc-2023-None"
    assert old["is_revised"] is False and len(old["revisions"]) == 1


def test_a_renamed_cash_flow_line_still_meets_its_earlier_quarter(service, db):
    """The second quarter is the half year less the first. The last filing loaded here
    is an old one again, whose tag is no longer the name of the row."""
    statement = {"statement": "cashflow"}
    old, new = "co:ShareBuybacks", "us-gaap:PaymentsForRepurchaseOfCommonStock"
    label = "Repurchases of common stock"
    filings = [
        (2022, {old: (label, 10, None)}, 1),
        (2022, {old: (label, 25, None)}, 2),
        (2023, {old: (label, 12, 10)}, 1),
        (2023, {new: (label, 30, 25)}, 2),
        (2022, {old: (label, 25, None)}, 2),
    ]
    for n, (year, lines, quarter) in enumerate(filings):
        if n == 4:
            db["concept_values_quarterly"].delete_many(
                {"reporting_period.fiscal_year": 2022, "reporting_period.quarter": 2}
            )
        bundle = _bundle(year, lines, quarter=quarter, **statement)
        assert service.persist_statement_bundle(bundle, verifier=VerifyEverything())
        accession = bundle.accession_number
        service.quarterly_service.process_company_from_statements(
            CIK,
            [
                {
                    "statement_type": "cashflow",
                    "reporting_period": bundle.reporting_period,
                    "data": bundle.concepts,
                    "_filing_doc": {"form_type": "10-Q", "accession_number": accession},
                    "_rows": service.rows_of_statement[(accession, "cashflow")],
                }
            ],
        )

    (row,) = db["normalized_concepts_quarterly"].find({"concept": {"$in": [old, new]}})
    values = {
        (v["reporting_period"]["fiscal_year"], v["reporting_period"]["quarter"]): v
        for v in db["concept_values_quarterly"].find({"concept_id": row["_id"]})
    }
    assert {k: v["value"] for k, v in values.items()} == {
        (2022, 1): 10,
        (2022, 2): 15,
        (2023, 1): 12,
        (2023, 2): 18,
    }
    assert values[(2023, 1)]["reported_concept"] == old
    assert values[(2023, 2)]["reported_concept"] == new


def _year_end(service, db, year, lines, before_year):
    """A 10-Q for the first quarter that repeats the last year-end balance."""
    bundle = _bundle(
        year, {t: (label, now, None) for t, (label, now, _) in lines.items()}, quarter=1
    )
    bundle.comparative_periods = [
        {
            "target_form_type": "10-K",
            "period_kind": "annual",
            "reporting_period": {
                "fiscal_year": before_year,
                "period_date": f"{before_year}-12-31",
            },
            "concepts": [
                {"concept": tag, "label": label, "value": float(before)}
                for tag, (label, _, before) in lines.items()
            ],
            "dimensional_facts": [],
        }
    ]
    assert service.persist_statement_bundle(bundle, verifier=VerifyEverything())
    assert service.last_write_failures == []


def test_a_quarterly_filing_does_not_put_a_moved_tag_on_the_old_line(service, db):
    """The tag of partners payable now means accounts payable (D-254)."""
    other = "us-gaap:AccountsPayableOtherCurrent"
    _load(
        service,
        2020,
        {
            PAYABLE: ("Accounts payable", 1331e6, None),
            TRADE: ("Partners payable", 1093e6, None),
        },
    )
    moved = {
        TRADE: ("Accounts payable", 1076e6, 1331e6),
        other: ("Partners payable", 1052e6, 1093e6),
    }
    _year_end(service, db, 2021, moved, 2020)

    rows = {r["label"]: r for r in db["normalized_concepts_annual"].find({})}
    assert set(rows) == {"Accounts payable", "Partners payable"}
    series = _series(db)
    assert series[rows["Accounts payable"]["line_id"]] == {2020: 1331e6}
    assert series[rows["Partners payable"]["line_id"]] == {2020: 1093e6}


def _with_paths(bundle, paths):
    for item in bundle.concepts:
        item["path"] = paths[item["concept"]]
        item["order_key"] = "a"
    return bundle


def test_a_line_merged_into_another_is_emptied_for_the_earlier_year(service, db):
    """The later filing's figure for the other line holds this one too (D-255)."""
    total, accrued = "us-gaap:LiabilitiesCurrent", "us-gaap:AccruedLiabilitiesCurrent"
    deposits = "us-gaap:ContractWithCustomerLiabilityCurrent"
    paths = {total: "002", PAYABLE: "002.001", accrued: "002.002", deposits: "002.003"}
    first = {
        total: ("Total current liabilities", 100e6, None),
        PAYABLE: ("Accounts payable", 30e6, None),
        accrued: ("Accrued expenses", 60e6, None),
        deposits: ("Deferred revenue and deposits", 10e6, None),
    }
    second = {
        total: ("Total current liabilities", 120e6, 100e6),
        PAYABLE: ("Accounts payable", 40e6, 30e6),
        accrued: ("Accrued expenses", 80e6, 70e6),
    }
    for year, lines in ((2021, first), (2022, second)):
        assert service.persist_statement_bundle(
            _with_paths(_bundle(year, lines), paths), verifier=VerifyEverything()
        )

    row = db["normalized_concepts_annual"].find_one({"concept": deposits})
    (value,) = db["concept_values_annual"].find({"concept_id": row["_id"]})
    assert value["value"] is None and value["is_revised"] is True
    assert value["as_reported"]["value"] == 10e6
    assert value["merged_away"]["accession_number"] == "acc-2022-None"
    line = db["normalized_concepts_annual"].find_one({"concept": accrued})
    assert _series(db)[line["line_id"]] == {2021: 70e6, 2022: 80e6}

    # D-288: the older filing read again does not bring the line back
    assert service.persist_statement_bundle(
        _with_paths(_bundle(2021, first), paths), verifier=VerifyEverything()
    )
    (value,) = db["concept_values_annual"].find({"concept_id": row["_id"]})
    assert value["value"] is None and value["merged_away"]


class NoInlineXbrl(VerifyEverything):
    """A filing page without tagged cells: the figures keep the sign of the XBRL."""

    def _sign(self, value, concept=""):
        raise SignVerificationError("no cell")


def _original_page(monkeypatch, *rows):
    cells = "".join(f"<tr><td>{label}</td><td>{n}</td></tr>" for label, n in rows)
    monkeypatch.setattr(
        "gotham.application.normalization.revisions.evidence.fetch_sec_filing_html",
        lambda *a, **k: f"<html><body><table>{cells}</table></body></html>",
    )


def _figure(db, tag, year):
    row = db["normalized_concepts_annual"].find_one({"concept": tag})
    return db["concept_values_annual"].find_one(
        {"concept_id": row["_id"], "reporting_period.fiscal_year": year}
    )


def test_a_misread_figure_is_corrected_from_a_page_without_inline_xbrl(
    service, db, monkeypatch
):
    """D-258: this raised KeyError and cost every later figure of the column."""
    _original_page(monkeypatch, ("Accounts payable", "9,000"), ("Trade", "7,000"))
    _load(service, 2022, {PAYABLE: ("Accounts payable", 5e9, None)})
    lines = {PAYABLE: ("Accounts payable", 6e9, 9e9)}
    assert service.persist_statement_bundle(
        _bundle(2023, lines), verifier=NoInlineXbrl()
    )

    assert service.last_write_failures == []
    stored = _figure(db, PAYABLE, 2022)
    assert stored["value"] == 9e9 and stored["legacy_correction"]
    assert stored["sign_info"] == {"sign_from": "xbrl"}


def test_one_figure_that_fails_does_not_cost_the_others(service, db, monkeypatch):
    first = {PAYABLE: ("Accounts payable", 50, None), TRADE: ("Trade", 20, None)}
    _load(service, 2022, first)
    write = service._create_value_record

    def fails_once(**kwargs):
        if kwargs.get("is_comparative") and kwargs["item"]["concept"] == PAYABLE:
            raise KeyError("x")
        return write(**kwargs)

    monkeypatch.setattr(service, "_create_value_record", fails_once)
    later = {PAYABLE: ("Accounts payable", 60, 55), TRADE: ("Trade", 30, 25)}
    service.persist_statement_bundle(_bundle(2023, later), verifier=VerifyEverything())

    assert _figure(db, TRADE, 2022)["value"] == 25
    assert [f["concept"] for f in service.last_write_failures] == [PAYABLE]


def test_a_computed_quarter_is_not_corrected_from_the_filing_page(service, monkeypatch):
    _original_page(monkeypatch, ("Net income", "5,105"))
    stored = {"value": 5.106e9, "accession_number": "a", "derived": {"method": "x"}}
    item = {"concept": "us-gaap:NetIncomeLoss", "label": "Net income"}

    def check(doc):
        return service._is_legacy_stale_extraction(CIK, doc, 5.105e9, "b", item)

    assert check(stored) is None
    assert check({**stored, "derived": None})


def test_a_figure_with_its_own_fact_is_never_taken_for_a_misread(service, monkeypatch):
    """D-285: the page also shows a part of the line under a similar label."""
    _original_page(monkeypatch, ("Restricted cash", "99"))
    item = {"concept": "us-gaap:RestrictedCash", "label": "Restricted cash"}
    stored = {"value": 965e6, "accession_number": "a"}

    def check(doc):
        return service._is_legacy_stale_extraction(CIK, doc, 99e6, "b", item)

    assert check(stored)  # nothing says where the stored figure came from
    assert check({**stored, "fact_id": "f1"}) is None
    first = {"value": 965e6, "accession_number": "a", "fact_id": "f1"}
    assert check({**stored, "as_reported": first}) is None


INVESTING = "us-gaap:NetCashProvidedByUsedInInvestingActivities"


def _quarters(service, db, *filings):
    """``filings``: ``(year, quarter, lines)`` in millions, all under investing."""
    period = ("reporting_period.fiscal_year", "reporting_period.quarter")
    db.concept_values_quarterly.create_index(
        [(name, 1) for name in ("cik", "concept_id", *period)], unique=True
    )
    for year, quarter, lines in filings:
        scaled = {
            tag: (tag, now * 1e6, None if before is None else before * 1e6)
            for tag, (now, before) in lines.items()
        }
        paths = {INVESTING: "002", "x:Capex": "002.001", "x:Other": "002.002"}
        paths |= {"x:Deals": "002.003", "x:Stakes": "002.004"}
        bundle = _bundle(year, scaled, statement="cashflow", quarter=quarter)
        assert service.persist_statement_bundle(
            _with_paths(bundle, paths), verifier=VerifyEverything()
        )
        rows = service.rows_of_statement[(bundle.accession_number, "cashflow")]
        service.quarterly_service.process_company_from_statements(
            CIK,
            [
                {
                    "statement_type": "cashflow",
                    "reporting_period": bundle.reporting_period,
                    "data": bundle.concepts,
                    "_filing_doc": {
                        "form_type": "10-Q",
                        "accession_number": bundle.accession_number,
                    },
                    "_rows": rows,
                }
            ],
        )
    tags = {r["_id"]: r["concept"] for r in db.normalized_concepts_quarterly.find({})}
    return {
        (tags[v["concept_id"]], v["reporting_period"]["fiscal_year"])
        + (v["reporting_period"]["quarter"],): v["value"] and v["value"] / 1e6
        for v in db.concept_values_quarterly.find({})
    }


def test_the_second_quarter_of_a_line_whose_first_quarter_was_merged(service, db):
    """D-298: the first quarter's 33 went into "other"; the half year still has it."""
    values = _quarters(
        service,
        db,
        (
            2020,
            1,
            {INVESTING: (-175, None), "x:Capex": (-100, None)}
            | {"x:Other": (-42, None), "x:Deals": (-33, None)},
        ),
        (
            2020,
            2,
            {INVESTING: (-960, None), "x:Capex": (-300, None)}
            | {"x:Other": (-288, None), "x:Deals": (-372, None)},
        ),
        (
            2021,
            1,
            {INVESTING: (-120, -175), "x:Capex": (-110, -100)}
            | {"x:Other": (-10, -75)},
        ),
        (
            2021,
            2,
            {INVESTING: (-300, -960), "x:Capex": (-250, -300)}
            | {"x:Other": (-20, -288), "x:Deals": (-30, -372)},
        ),
    )
    assert values[("x:Deals", 2020, 1)] is None
    assert values[("x:Other", 2020, 1)] == -75
    assert values[("x:Other", 2020, 2)] == -213
    assert values[("x:Deals", 2020, 2)] == -372
    assert values[(INVESTING, 2020, 2)] == -785


def test_a_line_split_off_later_gets_the_quarter_that_needs_it(service, db):
    """D-298: the half year gives stakes apart; no quarter before had that line."""
    values = _quarters(
        service,
        db,
        (
            2020,
            1,
            {INVESTING: (-100, None), "x:Capex": (-100, None)} | {"x:Other": (0, None)},
        ),
        (
            2020,
            2,
            {INVESTING: (-261, None), "x:Capex": (-200, None)}
            | {"x:Other": (-61, None)},
        ),
        (
            2021,
            1,
            {INVESTING: (-110, -100), "x:Capex": (-110, -100)} | {"x:Other": (0, 0)},
        ),
        (
            2021,
            2,
            {INVESTING: (-300, -261), "x:Capex": (-250, -200)}
            | {"x:Other": (0, 0), "x:Stakes": (-50, -61)},
        ),
    )
    assert values[("x:Other", 2020, 2)] == 0
    assert values[("x:Stakes", 2020, 2)] == -61


def test_the_end_of_a_load_keeps_a_quarter_that_a_later_filing_restated(service, db):
    """D-304: the quarters of all filings of a run are saved again when it ends."""
    period = ("reporting_period.fiscal_year", "reporting_period.quarter")
    db.concept_values_quarterly.create_index(
        [(name, 1) for name in ("cik", "concept_id", *period)], unique=True
    )
    saved = []
    for year, now, before in ((2016, 1510e6, None), (2017, 3064e6, 1738e6)):
        lines = {"us-gaap:NetIncomeLoss": ("us-gaap:NetIncomeLoss", now, before)}
        bundle = _bundle(year, lines, statement="income", quarter=1)
        assert service.persist_statement_bundle(bundle, verifier=VerifyEverything())
        saved.append(
            {
                "statement_type": "income",
                "reporting_period": bundle.reporting_period,
                "data": bundle.concepts,
                "_filing_doc": {
                    "form_type": "10-Q",
                    "accession_number": bundle.accession_number,
                },
                "_rows": service.rows_of_statement[(bundle.accession_number, "income")],
            }
        )
    service.quarterly_service.process_company_from_statements(CIK, saved)
    values = {
        v["reporting_period"]["fiscal_year"]: v["value"]
        for v in db.concept_values_quarterly.find({})
    }
    assert values == {2016: 1738e6, 2017: 3064e6}


def test_an_older_cash_flow_filing_loaded_again_keeps_the_restated_quarter(service, db):
    """D-313: accounts payable went from 36 back to the 70 first filed."""
    period = ("reporting_period.fiscal_year", "reporting_period.quarter")
    db.concept_values_quarterly.create_index(
        [(name, 1) for name in ("cik", "concept_id", *period)], unique=True
    )
    tag = "us-gaap:IncreaseDecreaseInAccountsPayable"
    runs = []
    for year, now, before in ((2022, 70e6, None), (2023, 255e6, 36e6)):
        bundle = _bundle(
            year, {tag: (tag, now, before)}, statement="cashflow", quarter=1
        )
        assert service.persist_statement_bundle(bundle, verifier=VerifyEverything())
        runs.append(
            {
                "statement_type": "cashflow",
                "reporting_period": bundle.reporting_period,
                "data": bundle.concepts,
                "_filing_doc": {
                    "form_type": "10-Q",
                    "accession_number": bundle.accession_number,
                },
                "_rows": service.rows_of_statement[
                    (bundle.accession_number, "cashflow")
                ],
            }
        )
    for run in (*runs, runs[0]):
        service.quarterly_service.process_company_from_statements(CIK, [run])
    values = {
        v["reporting_period"]["fiscal_year"]: v["value"]
        for v in db.concept_values_quarterly.find({})
    }
    assert values == {2022: 36e6, 2023: 255e6}


def test_a_restated_cash_flow_figure_keeps_its_printed_sign(service, db):
    """D-321: 887, then 1,572 for the same year with the XBRL sign turned."""
    tag = "us-gaap:OtherNoncashIncomeExpense"
    for year, now, before, turned in (
        (2011, 887e6, None, False),
        (2012, 19095e6, 1572e6, True),
    ):
        bundle = _bundle(year, {tag: (tag, now, before)}, statement="cashflow")
        mark = {"sign_from": "filing_page", "reversed": turned}
        items = [*bundle.concepts]
        for period in bundle.comparative_periods or []:
            items += period["concepts"]
        for item in items:
            item["sign_info"] = mark
        assert service.persist_statement_bundle(
            bundle, verifier=UnavailableHtmlVerifier("no page")
        )
    values = {
        v["reporting_period"]["fiscal_year"]: v["value"]
        for v in db.concept_values_annual.find({})
    }
    assert values == {2011: 1572e6, 2012: 19095e6}
