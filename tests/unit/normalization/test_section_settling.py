"""The company stage stores what the section totals prove (D-292 to D-300)."""

import mongomock
import pytest

from gotham.application.normalization.leftover_rows import join_leftover_rows
from gotham.application.normalization.section_totals import (
    recalculate_q4,
    settle_sections,
)

M = 1e6
DERIVED = {"source": "derived_accounting_identity", "calculated": True}


@pytest.fixture
def db():
    return mongomock.MongoClient().db


def _add(db, kind, statement, rows):
    """``rows``: ``{tag: (path, {period: millions or fields})}``; one line id per tag."""
    base = {"cik": "1", "statement_type": statement}
    for n, (tag, (path, figures)) in enumerate(rows.items()):
        row = f"{kind}-{tag}"
        db[f"normalized_concepts_{kind}"].insert_one(
            {
                **base,
                "_id": row,
                "concept": tag,
                "path": path,
                "order_key": "abcdefghij"[n],
                "line_id": f"ln_{tag}",
                "dimension_concept": False,
            }
        )
        for period, figure in figures.items():
            year, quarter = period if isinstance(period, tuple) else (period, None)
            fields = figure if isinstance(figure, dict) else {"value": figure}
            rp = {"fiscal_year": year, **({"quarter": quarter} if quarter else {})}
            db[f"concept_values_{kind}"].insert_one(
                {
                    **base,
                    "concept_id": row,
                    "dimension_value": False,
                    "accession_number": f"own-{year}",
                    "filing_date": f"{year + 1}-02-01",
                    "reporting_period": rp,
                    **fields,
                    "value": fields["value"] * M,
                }
            )


def _values(db, kind, tag):
    return {
        (v["reporting_period"]["fiscal_year"], v["reporting_period"].get("quarter")): v
        for v in db[f"concept_values_{kind}"].find({"concept_id": f"{kind}-{tag}"})
    }


def test_goodwill_moves_and_keeps_only_the_periods_that_are_its_own(db):
    _add(
        db,
        "annual",
        "balancesheet",
        {
            "x:Total": ("001", {2012: 1500, 2014: 900, 2015: 1000}),
            "x:Plant": ("001.001", {2012: 100, 2014: 200, 2015: 300}),
            "x:Combined": ("001.002", {2012: 1400}),
            "x:Goodwill": ("001.002.001", {2012: 590, 2014: 700, 2015: 700}),
            "x:Impaired": ("001.002.001.001", {2014: 1}),
        },
    )
    assert settle_sections(db, "1")["lifted"] == 1
    paths = {r["concept"]: r["path"] for r in db.normalized_concepts_annual.find({})}
    assert paths["x:Goodwill"] == "001.003"
    assert paths["x:Impaired"] == "001.003.001"
    assert set(_values(db, "annual", "x:Goodwill")) == {(2014, None), (2015, None)}
    assert not any(settle_sections(db, "1").values())


def test_a_note_does_not_add_a_figure_the_year_already_has(db):
    note = {"value": 587, "source": "comparative_xbrl", "accession_number": "later"}
    _add(
        db,
        "annual",
        "balancesheet",
        {
            "x:Total": ("001", {2012: 3836}),
            "x:Plant": ("001.001", {2012: 2448}),
            "x:Combined": ("001.002", {2012: 1388}),
            "x:Goodwill": ("001.003", {2012: note}),
        },
    )
    assert settle_sections(db, "1")["dropped"] == 1
    assert _values(db, "annual", "x:Goodwill") == {}


def test_an_unprinted_subtotal_is_calculated_and_follows_its_lines(db):
    _add(
        db,
        "annual",
        "balancesheet",
        {
            "x:Total": ("001", {2022: 100, 2023: 110, 2024: 160}),
            "x:Debt": ("001.001", {2022: 70, 2023: 75, 2024: 100}),
            "x:Other": ("001.002", {2022: 30, 2023: 35}),
            "x:Taxes": ("001.002.001", {2022: 20, 2023: 25, 2024: 45}),
            "x:Rest": ("001.002.002", {2022: 10, 2023: 10, 2024: 15}),
        },
    )
    assert settle_sections(db, "1")["subtotals"] == 1
    made = _values(db, "annual", "x:Other")[(2024, None)]
    assert made["value"] == 60 * M and made["calculated"] is True
    assert made["derived"]["method"] == "sum_of_lines"

    # one line and the total restated: the subtotal is calculated again
    for tag, value in (("x:Taxes", 50), ("x:Total", 165)):
        db.concept_values_annual.update_one(
            {"concept_id": f"annual-{tag}", "reporting_period.fiscal_year": 2024},
            {"$set": {"value": value * M}},
        )
    assert settle_sections(db, "1")["subtotals"] == 1
    assert _values(db, "annual", "x:Other")[(2024, None)]["value"] == 65 * M


def test_a_restated_total_restates_the_rest_calculated_from_it(db):
    restated = {
        "value": 52262,
        "accession_number": "later",
        "filing_date": "2017-02-03",
        "is_revised": True,
    }
    _add(
        db,
        "quarterly",
        "balancesheet",
        {
            "us-gaap:Assets": ("001", {(2016, 1): restated}),
            "us-gaap:AssetsCurrent": ("001.001", {(2016, 1): 23812}),
            "us-gaap:AssetsNoncurrent": (
                "001.002",
                {(2016, 1): {"value": 28263, **DERIVED}},
            ),
            "x:Plant": ("001.002.001", {(2016, 1): 24496}),
            "x:Taxes": ("001.002.002", {(2016, 1): 3953}),
        },
    )
    assert settle_sections(db, "1")["restated"] == 1
    rest = _values(db, "quarterly", "us-gaap:AssetsNoncurrent")[(2016, 1)]
    assert rest["value"] == 28450 * M
    assert rest["as_reported"]["value"] == 28263 * M
    assert rest["revised_info"]["revised_by_accession"] == "later"
    assert [r["value"] for r in rest["revisions"]] == [28263 * M, 28450 * M]


def _cash_flow(db, annual, quarterly):
    _add(db, "annual", "cashflow", annual)
    _add(db, "quarterly", "cashflow", quarterly)


def test_a_line_only_the_annual_filing_has_is_in_the_fourth_quarter(db):
    quarters = {(2025, q): -10 for q in (1, 2, 3)}
    _cash_flow(
        db,
        {
            "x:Investing": ("002", {2025: -45}),
            "x:Capex": ("002.001", {2025: -70}),
            "x:VentureSale": ("002.002", {2025: 25}),
        },
        {
            "x:Investing": ("002", {**quarters, (2025, 4): -15}),
            "x:Capex": ("002.001", {**quarters, (2025, 4): -40}),
        },
    )
    assert settle_sections(db, "1")["fourth_quarters"] == 1
    row = db.normalized_concepts_quarterly.find_one({"concept": "x:VentureSale"})
    assert row["line_id"] == "ln_x:VentureSale" and row["path"] == "002.002"
    (value,) = db.concept_values_quarterly.find({"concept_id": row["_id"]})
    assert value["value"] == 25 * M and value["reporting_period"]["quarter"] == 4
    assert not any(settle_sections(db, "1").values())


def test_a_line_that_turned_in_the_fourth_quarter_is_no_sign_error(db):
    """D-300: 8, 10 and 1, and -64 for the year. The section needs the -83."""
    _cash_flow(
        db,
        {
            "x:Operating": ("001", {2018: 236}),
            "x:Income": ("001.001", {2018: 300}),
            "x:Other": ("001.002", {2018: -64}),
        },
        {
            "x:Operating": (
                "001",
                {(2018, 1): 78, (2018, 2): 80, (2018, 3): 71, (2018, 4): 7},
            ),
            "x:Income": (
                "001.001",
                {(2018, 1): 70, (2018, 2): 70, (2018, 3): 70, (2018, 4): 90},
            ),
            "x:Other": ("001.002", {(2018, 1): 8, (2018, 2): 10, (2018, 3): 1}),
        },
    )
    assert settle_sections(db, "1")["fourth_quarters"] == 1
    assert _values(db, "quarterly", "x:Other")[(2018, 4)]["value"] == -83 * M


def _took_over_a_year_end_line():
    """The next 10-K put a line of the year alone (463) into "other" (178)."""
    later = {
        "value": 641,
        "is_revised": True,
        "accession_number": "later",
        "as_reported": {"value": 178 * M, "accession_number": "own-2022"},
        "revised_info": {"revised_by_accession": "later"},
    }
    gone = {
        "value": 0,
        "merged_away": {"accession_number": "later"},
        "as_reported": {"value": 463 * M, "accession_number": "own-2022"},
    }
    annual = {
        "x:Operating": ("001", {2022: 1041}),
        "x:Income": ("001.001", {2022: 400}),
        "x:Other": ("001.002", {2022: later}),
        "x:Loss": ("001.003", {2022: gone}),
    }
    income = {(2022, 1): 100, (2022, 2): 100, (2022, 3): 100, (2022, 4): 100}
    quarterly = {
        "x:Operating": (
            "001",
            {(2022, 1): 110, (2022, 2): 130, (2022, 3): 131, (2022, 4): 670},
        ),
        "x:Income": ("001.001", income),
        "x:Other": (
            "001.002",
            {(2022, 1): 10, (2022, 2): 30, (2022, 3): 31, (2022, 4): 107},
        ),
    }
    return annual, quarterly


def test_a_year_end_line_put_into_another_one_is_in_its_fourth_quarter(db):
    """D-302: Q4 of "other" was still 178 less its quarters."""
    _cash_flow(db, *_took_over_a_year_end_line())
    db.concept_values_annual.update_one(
        {"concept_id": "annual-x:Loss"}, {"$set": {"value": None}}
    )
    assert settle_sections(db, "1")["fourth_quarters"] == 1
    assert _values(db, "quarterly", "x:Other")[(2022, 4)]["value"] == 570 * M
    assert not any(settle_sections(db, "1").values())


def test_calculating_q4_again_keeps_what_the_sections_prove(db):
    _cash_flow(db, *_took_over_a_year_end_line())
    db.concept_values_annual.update_one(
        {"concept_id": "annual-x:Loss"}, {"$set": {"value": None}}
    )
    settle_sections(db, "1")
    for mode in ("upsert", "replace"):
        recalculate_q4(db, "1", mode=mode)
        q4 = _values(db, "quarterly", "x:Other")[(2022, 4)]
        assert q4["value"] == 570 * M


def test_a_new_line_in_the_middle_of_the_year_is_split_from_the_old_one(db):
    """D-311: 42,404 of the half year was stored as the second quarter."""
    ytd = {
        "value": -42,
        "derived": {"method": "quarter_from_ytd", "inputs": [{"value": -42 * M}]},
    }
    _cash_flow(
        db,
        {},
        {
            "x:Investing": ("002", {(2027, 1): -20, (2027, 2): -26}),
            "x:Capex": ("002.001", {(2027, 1): -2, (2027, 2): -2}),
            "x:Old": ("002.002", {(2027, 1): -18}),
            "x:New": ("002.003", {(2027, 2): ytd}),
        },
    )
    settle_sections(db, "1")
    new = _values(db, "quarterly", "x:New")[(2027, 2)]
    assert new["value"] == -24 * M
    assert [i["value"] for i in new["derived"]["inputs"]] == [-42 * M, -18 * M]
    assert not any(settle_sections(db, "1").values())


def test_a_year_only_line_is_found_although_a_quarter_was_restated(db):
    """D-312: the later 10-Q moved 25 of Q2 to a line it had not in that year."""
    capex = {(2026, q): -10 for q in (1, 2, 3)}
    fourth = {"value": -35, "as_reported": {"value": -10 * M}}
    _cash_flow(
        db,
        {
            "x:Investing": ("002", {2026: -1340}),
            "x:Capex": ("002.001", {2026: -40}),
            "x:Purchase": ("002.002", {2026: -1300}),
        },
        {
            "x:Investing": ("002", {**capex, (2026, 4): -1310}),
            "x:Capex": ("002.001", {**capex, (2026, 2): 15, (2026, 4): fourth}),
        },
    )
    assert settle_sections(db, "1")["fourth_quarters"] == 1
    row = db.normalized_concepts_quarterly.find_one({"concept": "x:Purchase"})
    (value,) = db.concept_values_quarterly.find({"concept_id": row["_id"]})
    assert value["value"] == -1300 * M


def test_a_half_restated_quarter_goes_back_to_its_filing(db):
    """D-320, and the line only the later filing has goes with it."""

    def later(value, first=None):
        inputs = [{"value": value * M}]
        doc = {
            "value": value,
            "source": "comparative_xbrl",
            "accession_number": "later",
            "derived": {"method": "quarter_from_ytd", "inputs": inputs},
        }
        if first is not None:
            doc["as_reported"] = {"value": first * M, "accession_number": "own"}
        return doc

    _cash_flow(
        db,
        {},
        {
            "x:Operating": ("001", {(2014, 3): 162}),
            "x:Income": ("001.001", {(2014, 3): 187}),
            "x:Other": ("001.002", {(2014, 3): later(-20, 3)}),
            "x:Accrued": ("001.003", {(2014, 3): later(-62, -28)}),
            "x:Gain": ("001.004", {(2014, 3): later(-9)}),
        },
    )
    assert settle_sections(db, "1")["kept"] == 3
    other = _values(db, "quarterly", "x:Other")[(2014, 3)]
    assert other["value"] == 3 * M and other["accession_number"] == "own"
    assert other["restated_in_part"]["value"] == -20 * M

    # the same filing read again corrects the figure, which has no derivation any more
    for tag, again in (("Other", later(-20, 3)), ("Accrued", later(-62, -28))):
        again.pop("derived")
        again["value"] *= M
        db.concept_values_quarterly.update_one(
            {"concept_id": f"quarterly-x:{tag}"}, {"$set": again}
        )
    assert settle_sections(db, "1")["kept"] == 2
    other = _values(db, "quarterly", "x:Other")[(2014, 3)]
    assert other["value"] == 3 * M
    assert other["restated_in_part"]["derived"]["method"] == "quarter_from_ytd"
    assert _values(db, "quarterly", "x:Accrued")[(2014, 3)]["value"] == -28 * M
    assert _values(db, "quarterly", "x:Gain") == {}
    assert not any(settle_sections(db, "1").values())


def _line_ids(db, kind, tag):
    return {
        r["path"]: r["line_id"]
        for r in db[f"normalized_concepts_{kind}"].find({"concept": tag})
    }


def test_a_line_that_moved_has_a_row_in_both_places(db):
    """D-324: no figure is lost or changed, and both cadences have the same two lines."""
    rows = {
        "x:Total": ("001", [100, 110, 150, 190]),
        "x:Plant": ("001.001", [70, 75, 80, 90]),
        "x:Other": ("001.002", [30, 35, 30, 40]),
        "x:Stakes": ("001.002.001", [10, 12, 40, 60]),
        "x:Rest": ("001.002.002", [20, 23, 30, 40]),
    }
    years = (2021, 2022, 2023, 2024)
    for kind, periods in (("annual", years), ("quarterly", [(y, 4) for y in years])):
        stored = {
            t: (p, dict(zip(periods, v, strict=True))) for t, (p, v) in rows.items()
        }
        _add(db, kind, "balancesheet", stored)
    assert settle_sections(db, "1")["placed"] == 2

    def places(kind):
        return {
            r["path"]: sorted(
                (v["reporting_period"]["fiscal_year"], v["value"] / M)
                for v in db[f"concept_values_{kind}"].find({"concept_id": r["_id"]})
            )
            for r in db[f"normalized_concepts_{kind}"].find({"concept": "x:Stakes"})
        }

    both = {
        "001.002.001": [(2021, 10), (2022, 12)],
        "001.003": [(2023, 40), (2024, 60)],
    }
    assert places("annual") == places("quarterly") == both
    ids = _line_ids(db, "annual", "x:Stakes")
    assert ids == _line_ids(db, "quarterly", "x:Stakes")
    assert ids["001.002.001"] == "ln_x:Stakes" and len(set(ids.values())) == 2
    assert not any(settle_sections(db, "1").values())

    # the join of leftover rows leaves the two apart, and a new filing's figure that lands
    # on the old row goes to the new one
    join_leftover_rows(db, "1", "annual", lambda *_: pytest.fail("joined"))
    for tag, value in (("Total", 200), ("Plant", 90), ("Other", 40), ("Stakes", 70)):
        old = db.concept_values_annual.find_one({"concept_id": f"annual-x:{tag}"})
        old.pop("_id")
        old |= {"value": value * M, "reporting_period": {"fiscal_year": 2025}}
        db.concept_values_annual.insert_one(old)
    second = db.normalized_concepts_annual.find_one({"path": "001.003"})["_id"]
    emptied = {**old, "concept_id": second, "value": None}  # a unique index holds
    emptied.pop("_id")
    db.concept_values_annual.insert_one(emptied)
    db.concept_values_annual.create_index(
        [("concept_id", 1), ("reporting_period.fiscal_year", 1)], unique=True
    )
    assert settle_sections(db, "1")["placed"] == 1
    assert (2025, 70) in places("annual")["001.003"]


def test_a_line_the_next_filing_put_into_another_is_emptied(db):
    restated = {
        "value": 277,
        "is_revised": True,
        "as_reported": {"value": 271 * M, "accession_number": "own-2017"},
        "accession_number": "own-2018",
        "form_type": "10-K",
        "filing_date": "2019-02-01",
    }
    _add(
        db,
        "annual",
        "balancesheet",
        {
            "x:Total": ("001", {2017: 2260}),
            "x:Debt": ("001.001", {2017: 1983}),
            "x:Other": ("001.002", {2017: restated}),
            "x:Leases": ("001.003", {2017: 6}),
        },
    )
    assert settle_sections(db, "1")["merged"] == 1
    leases = _values(db, "annual", "x:Leases")[(2017, None)]
    assert leases["value"] is None and leases["as_reported"]["value"] == 6 * M
    assert leases["merged_away"]["accession_number"] == "own-2018"
    assert not any(settle_sections(db, "1").values())


def test_a_line_emptied_as_merged_comes_back_when_the_section_needs_it(db):
    _add(
        db,
        "annual",
        "balancesheet",
        {
            "x:Total": ("001", {2015: 1873}),
            "x:Other": ("001.001", {2015: 489}),
            "x:Debt": ("001.002", {2015: 1384}),
        },
    )
    db.concept_values_annual.update_one(
        {"concept_id": "annual-x:Debt"},
        {"$set": {"value": None, "merged_away": {"previous_value": 1384 * M}}},
    )
    assert settle_sections(db, "1")["refilled"] == 1
    debt = _values(db, "annual", "x:Debt")[(2015, None)]
    assert debt["value"] == 1384 * M and "merged_away" not in debt


def _restated(value, *before, by="later", **fields):
    return {
        "value": value,
        "is_revised": True,
        "source": "comparative_xbrl",
        "accession_number": by,
        "filing_date": "2030-02-01",
        "revised_info": {"revised_by_accession": by},
        "as_reported": {"value": before[0] * M, "accession_number": "own"},
        "revisions": [{"value": v * M, "accession_number": "own"} for v in before]
        + [{"value": value * M, "accession_number": by}],
        **fields,
    }


def test_a_cash_flow_line_put_into_another_is_emptied_and_the_quarter_follows(db):
    """D-328"""
    quarters = {(2013, 1): 1, (2013, 2): 2, (2013, 3): 3}
    _cash_flow(
        db,
        {
            "x:Total": ("001", {2013: 137}),
            "x:Income": ("001.001", {2013: 120}),
            "x:Prepaid": ("001.002", {2013: _restated(17, 9)}),
            "x:Deposits": ("001.003", {2013: 8}),
        },
        {
            "x:Total": ("001", {p: v * 13 for p, v in quarters.items()}),
            "x:Income": ("001.001", {p: v * 10 for p, v in quarters.items()}),
            "x:Prepaid": ("001.002", {p: v * 2 for p, v in quarters.items()}),
            "x:Deposits": ("001.003", quarters),
        },
    )
    assert settle_sections(db, "1")["merged"] == 1
    deposits = _values(db, "annual", "x:Deposits")[(2013, None)]
    assert deposits["value"] is None
    assert deposits["merged_away"]["accession_number"] == "later"
    fourth = [
        _values(db, "quarterly", tag)[(2013, 4)]["value"] / M
        for tag in ("x:Income", "x:Prepaid", "x:Deposits")
    ]
    assert sum(fourth) == 137 - 13 * 6
    assert not any(settle_sections(db, "1").values())


@pytest.mark.parametrize("decimals", ["-6", "-5"])
def test_an_exact_figure_stays_when_a_later_filing_rounds_it(db, decimals):
    """D-329; only a filing in full millions rounds"""
    _cash_flow(
        db,
        {
            "x:Total": ("001", {2013: 905.656}),
            "x:Income": ("001.001", {2013: 940.112}),
            "x:Stock": ("001.002", {2013: 6.617}),
            "x:Other": ("001.003", {2013: _restated(-42, -41.073, decimals=decimals)}),
        },
        {},
    )
    settle_sections(db, "1")
    other = _values(db, "annual", "x:Other")[(2013, None)]
    exact = -41.073 * M if decimals == "-6" else -42 * M
    assert other["value"] == exact
    assert not any(settle_sections(db, "1").values())

    # its own filing read again brings the newest revision back, without its precision
    given = {"value": -42 * M, "decimals": decimals}
    db.concept_values_annual.update_one(
        {"_id": other["_id"]},
        {"$set": {"value": -42 * M, "revisions": [given]}, "$unset": {"decimals": ""}},
    )
    db.concept_values_annual.update_one(
        {"_id": other["_id"]},
        {"$push": {"revisions": {"$each": [{"value": -41.073 * M}], "$position": 0}}},
    )
    settle_sections(db, "1")
    assert _values(db, "annual", "x:Other")[(2013, None)]["value"] == exact


def test_a_line_that_takes_in_another_in_the_middle_of_the_year_is_split(db):
    """D-330: its new name says which line it was"""

    def named(value, label):
        derived = {"method": "quarter_from_ytd", "inputs": [{"value": value * M}]}
        return {"value": value, "reported_label": label, "derived": derived}

    _cash_flow(
        db,
        {},
        {
            "x:Total": ("002", {(2027, 1): -90, (2027, 2): -80, (2027, 3): -118}),
            "x:Plant": (
                "002.001",
                {
                    (2027, 1): named(-50, "Purchases of property"),
                    (2027, 2): named(-60, "Purchases of property"),
                    (2027, 3): named(-70, "Purchases of property"),
                },
            ),
            "x:Acquired": (
                "002.002",
                {
                    (2027, 1): named(-40, "Acquisitions, net of cash"),
                    (2027, 2): named(-5, "Acquisitions, net of cash"),
                    (2027, 3): named(-63, "Acquisitions, net of cash and other"),
                },
            ),
            "x:Other": ("002.003", {(2027, 2): named(-15, "Other")}),
        },
    )
    assert settle_sections(db, "1")["split"] == 1
    acquired = _values(db, "quarterly", "x:Acquired")
    assert acquired[(2027, 3)]["value"] == -48 * M
    assert acquired[(2027, 2)]["value"] == -5 * M
    assert not any(settle_sections(db, "1").values())


def test_a_fourth_quarter_goes_when_its_quarters_were_all_emptied(db):
    """D-332: 0 for the year less -17 was the fourth quarter of a line that is gone."""
    from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

    _cash_flow(
        db,
        {
            "x:Income": ("001.001", {2017: 40}),
            "x:Tax": ("001.002", {2017: 0}),
        },
        {
            "x:Income": ("001.001", {(2017, q): 10 for q in (1, 2, 3)}),
            "x:Tax": ("001.002", {(2017, 2): -17}),
            "x:Options": ("001.003", {}),
        },
    )
    # the line of the year is another row; only the tag of a quarter paired the two
    rows = db.normalized_concepts_annual
    rows.update_one({"_id": "annual-x:Tax"}, {"$set": {"line_id": "ln_x:Options"}})
    for kind in ("annual", "quarterly"):
        db[f"concept_values_{kind}"].update_many(
            {"concept_id": f"{kind}-x:Tax"}, {"$set": {"reported_concept": "x:Tax"}}
        )
    auto_calculate_q4_for_fiscal_year(db, "1", 2017, statement_types=["cashflow"])
    assert _values(db, "quarterly", "x:Tax")[(2017, 4)]["value"] == 17 * M
    db.concept_values_quarterly.update_one(
        {"concept_id": "quarterly-x:Tax", "reporting_period.quarter": 2},
        {"$set": {"value": None, "merged_away": {"accession_number": "later"}}},
    )
    auto_calculate_q4_for_fiscal_year(db, "1", 2017, statement_types=["cashflow"])
    assert (2017, 4) not in _values(db, "quarterly", "x:Tax")
    assert _values(db, "quarterly", "x:Income")[(2017, 4)]["value"] == 10 * M


def _by_path(db, kind, tag):
    return {
        r["path"]: {
            (
                v["reporting_period"]["fiscal_year"],
                v["reporting_period"].get("quarter"),
            ): v["value"] and v["value"] / M
            for v in db[f"concept_values_{kind}"].find({"concept_id": r["_id"]})
        }
        for r in db[f"normalized_concepts_{kind}"].find({"concept": tag})
    }


def test_a_line_the_total_is_less_by_keeps_its_figure(db):
    """D-334: marked on the row; nothing is moved, emptied or turned."""
    _add(
        db,
        "annual",
        "balancesheet",
        {
            "x:Securities": ("001", {2010: 1281, 2011: 1825}),
            "x:WithCash": ("001.001", {2010: 1593, 2011: 2176}),
            "x:Cash": ("001.002", {2010: 312, 2011: 351}),
        },
    )
    assert settle_sections(db, "1")["less"] == 1
    row = db.normalized_concepts_annual.find_one({"concept": "x:Cash"})
    assert row["taken_off"] is True
    assert _values(db, "annual", "x:Cash")[(2010, None)]["value"] == 312 * M
    assert not any(settle_sections(db, "1").values())


def _accrued(leases, other=100):
    periods = list(leases)
    return {
        "x:Payables": ("002", {}),
        "x:Accrued": ("002.001", {p: 1000 for p in periods}),
        "x:Wages": ("002.001.001", {p: 600 for p in periods}),
        "x:Taxes": ("002.001.002", {p: 300 for p in periods}),
        "x:Other": ("002.001.003", {p: other for p in periods}),
        "x:Leases": ("002.001.004", leases),
    }


def _name_other(db):
    for kind in ("annual", "quarterly"):
        db[f"normalized_concepts_{kind}"].update_one(
            {"concept": "x:Other"}, {"$set": {"label": "Other"}}
        )


def test_a_line_told_in_a_note_stands_under_the_other_line_in_both_cadences(db):
    """D-336: the figure stays, and one a later filing seemed to merge comes back."""
    _add(db, "quarterly", "balancesheet", _accrued({(2025, 3): 40, (2025, 4): 45}))
    _add(db, "annual", "balancesheet", _accrued({2025: 45}))
    merged = {"accession_number": "later", "previous_value": 45 * M}
    db.concept_values_annual.update_one(
        {"concept_id": "annual-x:Leases"},
        {"$set": {"value": None, "is_revised": True, "merged_away": merged}},
    )
    _name_other(db)
    settle_sections(db, "1")
    assert _by_path(db, "quarterly", "x:Leases") == {
        "002.001.004": {},
        "002.001.003.001": {(2025, 3): 40, (2025, 4): 45},
    }
    assert _by_path(db, "annual", "x:Leases")["002.001.003.001"] == {(2025, None): 45}
    assert _line_ids(db, "annual", "x:Leases") == _line_ids(db, "quarterly", "x:Leases")
    assert not any(settle_sections(db, "1").values())


def test_the_balance_sheet_itself_has_no_line_inside_another(db):
    rows = _accrued({(2025, 2): 40, (2025, 3): 40})
    rows["us-gaap:LiabilitiesCurrent"] = rows.pop("x:Accrued")
    _add(db, "quarterly", "balancesheet", rows)
    _name_other(db)
    settle_sections(db, "1")
    assert set(_by_path(db, "quarterly", "x:Leases")) == {"002.001.004"}


def test_lines_a_later_filing_left_out_are_emptied_in_the_year_and_its_quarter(db):
    """D-337: what the later filing gave for the year is the whole section."""
    by = {"accession_number": "later", "form_type": "10-K", "filing_date": "2027-02-01"}
    for kind, period in (("annual", 2025), ("quarterly", (2025, 4))):
        rows = _accrued({period: 45})
        rows["x:Interest"] = ("002.001.005", {period: 7})
        _add(db, kind, "balancesheet", rows)
    for tag in ("Wages", "Taxes", "Other"):
        db.concept_values_annual.update_one(
            {"concept_id": f"annual-x:{tag}"}, {"$set": {"given_by": [by]}}
        )
    assert settle_sections(db, "1")["merged"] == 1
    for kind, period in (("annual", (2025, None)), ("quarterly", (2025, 4))):
        for tag in ("x:Leases", "x:Interest"):
            value = _values(db, kind, tag)[period]
            assert value["value"] is None, (kind, tag)
            assert value["merged_away"]["accession_number"] == "later"
    assert not any(settle_sections(db, "1").values())


def test_a_year_end_note_line_gets_its_fourth_quarter(db):
    """D-338: the quarterly statement has the total and a part of its lines."""
    note = {
        "x:Assets": ("001", {2012: 120}),
        "x:Royalties": ("001.001", {2012: 15}),
        "x:Deposits": ("001.002", {2012: 105}),
    }
    _add(db, "annual", "balancesheet", note)
    quarter = {t: (p, {(2012, 4): v[2012]}) for t, (p, v) in note.items()}
    del quarter["x:Deposits"]
    _add(db, "quarterly", "balancesheet", quarter)
    assert settle_sections(db, "1")["fourth_quarters"] == 1
    assert list(_by_path(db, "quarterly", "x:Deposits").values()) == [{(2012, 4): 105}]
    assert not any(settle_sections(db, "1").values())


def test_a_line_known_to_be_in_the_other_line_is_shown_there_when_merged(db):
    """D-336: its figure is used by ratios in every other year."""
    _add(db, "annual", "balancesheet", _accrued({2023: 40, 2024: 45, 2025: 50}))
    merged = {"accession_number": "later", "previous_value": 50 * M}
    db.concept_values_annual.update_one(
        {"concept_id": "annual-x:Leases", "reporting_period.fiscal_year": 2025},
        {"$set": {"value": None, "is_revised": True, "merged_away": merged}},
    )
    db.concept_values_annual.update_one(
        {"concept_id": "annual-x:Other", "reporting_period.fiscal_year": 2025},
        {"$set": {"is_revised": True}},
    )
    _name_other(db)
    settle_sections(db, "1")
    assert _by_path(db, "annual", "x:Leases")["002.001.003.001"] == {
        (2023, None): 40,
        (2024, None): 45,
        (2025, None): 50,
    }
    assert not any(settle_sections(db, "1").values())


def _income(db, annual, quarterly):
    _add(db, "annual", "income", annual)
    _add(db, "quarterly", "income", quarterly)


def test_the_fourth_quarter_stands_on_the_quarters_the_year_was_filed_with(db):
    """D-339: the next year's 10-Qs took the gains out of "other", the 10-K did not."""

    def split(now, first):
        return {
            "value": now,
            "is_revised": True,
            "source": "comparative_xbrl",
            "as_reported": {"value": first * M, "accession_number": "own"},
        }

    interest = {(2026, q): 100 for q in (1, 2, 3, 4)}
    q4 = {"value": 9204, "as_reported": {"value": 5603 * M}}
    _income(
        db,
        {
            "x:Total": ("105", {2026: 9422}),
            "x:Interest": ("105.001", {2026: 400}),
            "x:Other": ("105.002", {2026: 9022}),
        },
        {
            "x:Total": (
                "105",
                {(2026, 1): -80, (2026, 2): 2336, (2026, 3): 1463, (2026, 4): 5703},
            ),
            "x:Interest": ("105.001", interest),
            "x:Other": (
                "105.002",
                {
                    (2026, 1): -180,
                    (2026, 2): split(-11, 2236),
                    (2026, 3): split(9, 1363),
                    (2026, 4): q4,
                },
            ),
            "x:Gains": ("105.003", {(2026, 2): 2247, (2026, 3): 1354}),
        },
    )

    def other(quarter):
        return _values(db, "quarterly", "x:Other")[(2026, quarter)]

    assert settle_sections(db, "1")["fourth_quarters"] == 1
    assert other(4)["value"] == 5603 * M
    assert [i["value"] / M for i in other(4)["derived"]["inputs"]] == [
        9022,
        -180,
        2236,
        1363,
    ]
    assert other(2)["value"] == -11 * M  # the quarters stay as they are now
    assert not any(settle_sections(db, "1").values())
    recalculate_q4(db, "1", mode="upsert", statement_types=["income"])
    assert other(4)["value"] == 5603 * M


def test_an_income_line_of_the_year_only_is_in_its_fourth_quarter(db):
    """D-339: a settlement in the last quarter, and a line that turned in it."""
    costs = {(2011, q): 300 for q in (1, 2, 3)}
    other = {(2011, 1): -1, (2011, 2): -1, (2011, 3): -4}
    _income(
        db,
        {
            "x:Costs": ("004", {2011: 1153}),
            "x:Research": ("004.001", {2011: 1210}),
            "x:Settlement": ("004.002", {2011: -57}),
            "x:Total": ("105", {2011: 44}),
            # the year has these two next to their total, not under it
            "x:Interest": ("007", {2011: 40}),
            "x:Other": ("008", {2011: 4}),
        },
        {
            "x:Costs": ("004", {**costs, (2011, 4): 253}),
            "x:Research": ("004.001", {**costs, (2011, 4): 310}),
            "x:Total": (
                "105",
                {(2011, 1): 9, (2011, 2): 9, (2011, 3): 6, (2011, 4): 20},
            ),
            "x:Interest": ("105.001", {(2011, q): 10 for q in (1, 2, 3, 4)}),
            "x:Other": ("105.002", other),
        },
    )
    settle_sections(db, "1")
    assert list(_by_path(db, "quarterly", "x:Settlement").values()) == [
        {(2011, 4): -57}
    ]
    assert _values(db, "quarterly", "x:Other")[(2011, 4)]["value"] == 10 * M
    assert not any(settle_sections(db, "1").values())


def test_an_outdated_fourth_quarter_with_the_other_sign_is_calculated_again(db):
    """D-339: 0, 1 and 0, and -2 for the year, is no sign error: the section needs -3."""
    old = {"value": 0, "as_reported": {"value": -3 * M}}
    _income(
        db,
        {"x:Total": ("102", {2020: 124}), "x:Other": ("008", {2020: -2})},
        {
            "x:Total": ("105", {(2020, 4): 26}),
            "x:Interest": ("105.001", {(2020, 4): 42}),
            "x:Expense": ("105.002", {(2020, 4): -13}),
            "x:Other": (
                "105.003",
                {(2020, 1): 0, (2020, 2): 1, (2020, 3): 0, (2020, 4): old},
            ),
        },
    )
    settle_sections(db, "1")
    assert _values(db, "quarterly", "x:Other")[(2020, 4)]["value"] == -3 * M
    assert not any(settle_sections(db, "1").values())


def test_calculating_q4_again_brings_no_balance_back_to_its_first_row(db):
    """D-336: the lease stands under "other" in the quarters, in the year it is needed."""
    _add(db, "quarterly", "balancesheet", _accrued({(2025, 3): 40, (2025, 4): 45}))
    _add(db, "annual", "balancesheet", _accrued({2025: 45}))
    _name_other(db)
    settle_sections(db, "1")
    before = _by_path(db, "quarterly", "x:Leases")
    db.normalized_concepts_annual.delete_one({"path": "002.001.003.001"})
    db.concept_values_annual.update_one(
        {"value": 45 * M}, {"$set": {"concept_id": "annual-x:Leases"}}
    )
    recalculate_q4(db, "1", mode="upsert")
    assert _by_path(db, "quarterly", "x:Leases") == before


def test_a_merge_in_another_section_does_not_move_the_fourth_quarter(db):
    """D-343: the quarters merged a line of the financing section, and the 10-K merged
    one of the operating section as well: there the quarters still have it."""
    late = {"accession_number": "late", "filing_date": "2019-02-21"}

    def gone(first):
        return {
            "value": 0,  # emptied below
            "is_revised": True,
            "as_reported": {"value": first * M, "accession_number": "own"},
            "merged_away": late,
        }

    def restated(now, first):
        return {
            "value": now,
            "is_revised": True,
            "as_reported": {"value": first * M, "accession_number": "own"},
            "revised_info": {"revised_by_accession": "late"},
        }

    def by_quarter(*figures):
        return {(2017, q): v for q, v in enumerate(figures, 1)}

    _add(
        db,
        "annual",
        "cashflow",
        {
            "x:Other": ("001.001", {2017: restated(33, 11)}),
            "x:Discount": ("001.002", {2017: gone(22)}),
            "x:Costs": ("003.001", {2017: gone(-8)}),
        },
    )
    _add(
        db,
        "quarterly",
        "cashflow",
        {
            "x:Other": ("001.001", by_quarter(-4, restated(11, 3), 1)),
            "x:Discount": ("001.002", by_quarter(8, 6, 6)),
            "x:Costs": ("003.001", by_quarter(-1, -1, gone(-4))),
        },
    )
    for kind in ("annual", "quarterly"):
        db[f"concept_values_{kind}"].update_many(
            {"merged_away": late}, {"$set": {"value": None}}
        )
    recalculate_q4(db, "1", mode="upsert", statement_types=["cashflow"])
    assert _values(db, "quarterly", "x:Other")[(2017, 4)]["value"] == 3 * M
    assert _values(db, "quarterly", "x:Discount")[(2017, 4)]["value"] == 2 * M


def test_free_cash_flow_follows_a_figure_that_was_settled_after_it(db):
    """D-343: 319 less 55 is 264, and not the 263 of an earlier state."""
    operating = "us-gaap:NetCashProvidedByUsedInOperatingActivities"
    capex = "us-gaap:PaymentsToAcquireProductiveAssets"
    seen = {"sec_html_sign": {"fact_id": "f"}}
    _add(
        db,
        "quarterly",
        "cashflow",
        {
            operating: ("001", {(2017, 1): {"value": 319, **seen}}),
            capex: ("002.001", {(2017, 1): {"value": -55, **seen}}),
            "system:FreeCashFlow": ("005.001", {(2017, 1): 263}),
        },
    )
    settle_sections(db, "1")
    free = _values(db, "quarterly", "system:FreeCashFlow")[(2017, 1)]
    assert free["value"] == 264 * M
