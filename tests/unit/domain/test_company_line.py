"""The lasting id of a statement line (D-236)."""

from itertools import count

import pytest

from gotham.domain.concepts.company_line import plan_lines


def _row(row_id, concept, **extra):
    return {
        "_id": row_id,
        "cik": "1",
        "statement_type": "income",
        "concept": concept,
        "dimension_concept": False,
        **extra,
    }


class Store:
    """The rows of both cadences and the lines, as a load leaves them."""

    def __init__(self):
        self.rows = {"annual": {}, "quarterly": {}}
        self.lines = {}
        self._ids = count(1)

    def load(self, cadence, *rows, period_end=None):
        for row in rows:
            self.rows[cadence].setdefault(row["_id"], {}).update(row)
        plan = plan_lines(
            self.rows[cadence].values(),
            self.lines.values(),
            cadence,
            period_end=period_end,
            make_id=lambda: f"L{next(self._ids)}",
        )
        for row_id, fields in plan.rows.items():
            self.rows[cadence][row_id].update(fields)
        self.lines.update(plan.lines)
        return plan

    def line(self, cadence, row_id):
        return self.rows[cadence][row_id]["line_id"]

    def delete_stock(self):
        self.rows = {"annual": {}, "quarterly": {}}


def test_annual_and_quarterly_rows_of_a_line_share_its_id():
    store = Store()
    store.load("annual", _row("a", "us-gaap:Revenues", aliases=["co:Sales"]))
    store.load("quarterly", _row("q", "co:Sales"), _row("q2", "us-gaap:Costs"))

    assert store.line("annual", "a") == store.line("quarterly", "q") == "L1"
    assert store.line("quarterly", "q2") == "L2"


def test_a_second_run_changes_nothing():
    store = Store()
    store.load("annual", _row("a", "us-gaap:Revenues"), period_end="2012-12-31")

    plan = store.load("annual", period_end="2013-12-31")

    assert plan.rows == {} and plan.lines == {}


def test_ids_survive_deleting_the_stock_and_loading_it_again():
    store = Store()
    store.load("annual", _row("a", "fb:Old"), period_end="2012-12-31")
    store.load("annual", _row("a", "meta:New", aliases=["fb:Old"]))
    store.delete_stock()

    store.load("annual", _row("b", "fb:Old"), period_end="2012-12-31")

    assert store.line("annual", "b") == "L1"


def test_two_lines_that_used_one_tag_in_turn_keep_their_own_ids_on_reload():
    store = Store()
    store.load("annual", _row("ap", "co:Payable"), period_end="2012-12-31")
    store.load(
        "annual",
        _row("ap", "co:Trade", aliases=["co:Payable"]),
        _row("wide", "co:Payable"),
        period_end="2020-12-31",
    )
    trade, wide = store.line("annual", "ap"), store.line("annual", "wide")
    store.delete_stock()

    store.load("annual", _row("x", "co:Payable"), period_end="2012-12-31")
    store.load("annual", _row("y", "co:Payable"), period_end="2020-12-31")

    assert (store.line("annual", "x"), store.line("annual", "y")) == (trade, wide)


def test_one_member_under_two_lines_is_two_lines():
    store = Store()
    member = {"dimension_concept": True, "dimension_signature": "Axis=co:EuropeMember"}
    store.load(
        "annual",
        _row("rev", "us-gaap:Revenues", path="001"),
        _row("cost", "us-gaap:Costs", path="002"),
        _row("r1", "co:EuropeMember", path="001.001", **member),
        _row("c1", "co:EuropeMember", path="002.001", **member),
    )

    assert store.line("annual", "r1") != store.line("annual", "c1")
    line = store.lines[store.line("annual", "r1")]
    assert line["breakdown_of"] == store.line("annual", "rev")
    assert line["dimension"] is True


def test_deep_nested_breakdown_inherits_owning_statement_line_from_path():
    store = Store()
    store.load(
        "annual",
        _row("rev", "us-gaap:Revenues", path="001"),
        _row("hdr", "custom:BySegment", path="001.001"),
        _row(
            "foa",
            "meta:FamilyOfAppsMember",
            path="001.001.001",
            dimension_concept=True,
            dimension_signature="Segment=meta:familyofappsmember",
        ),
        _row(
            "ads",
            "meta:AdvertisingMember",
            path="001.001.001.001",
            dimension_concept=True,
            dimension_signature="Segment=meta:familyofappsmember|Product=meta:advertisingmember",
        ),
    )

    rev_lid = store.line("annual", "rev")
    assert store.lines[store.line("annual", "hdr")]["breakdown_of"] == rev_lid
    assert store.lines[store.line("annual", "foa")]["breakdown_of"] == rev_lid
    assert store.lines[store.line("annual", "ads")]["breakdown_of"] == rev_lid


def _member(row_id, concept, path, concept_name):
    return _row(
        row_id,
        concept,
        path=path,
        concept_name=concept_name,
        dimension_concept=True,
        dimension_signature=f"Axis={concept}",
    )


@pytest.mark.parametrize("path", ["404.001", "555.002", "016.008"])
def test_a_member_without_a_place_breaks_down_the_line_it_was_filed_under(path):
    store = Store()
    store.load(
        "annual",
        _row("rev", "us-gaap:Revenues", path="001"),
        _row("x", "co:Unrelated", path=path[:3] if path[0] != "0" else "404"),
        _member("eu", "co:EuropeMember", path, "us-gaap:Revenues"),
    )

    line = store.lines[store.line("annual", "eu")]
    assert line["breakdown_of"] == store.line("annual", "rev")


def test_a_member_whose_tag_two_rows_have_is_linked_to_neither():
    store = Store()
    store.load(
        "annual",
        _row("a", "us-gaap:Revenues", path="001"),
        _row("b", "us-gaap:Revenues", path="002"),
        _member("eu", "co:EuropeMember", "404.001", "us-gaap:Revenues"),
    )

    assert store.lines[store.line("annual", "eu")]["breakdown_of"] is None


def test_a_parked_member_finds_its_line_again_when_that_has_no_link():
    store = Store()
    rows = (
        _row("rev", "us-gaap:Revenues", path="001"),
        _member("eu", "co:EuropeMember", "404", "us-gaap:Revenues"),
    )
    store.load("annual", *rows)
    known = store.line("annual", "eu")
    store.lines[known]["breakdown_of"] = None
    store.delete_stock()

    store.load("annual", *(dict(r) for r in rows))

    assert store.line("annual", "eu") == known


def test_a_member_on_the_statement_chooses_its_line_before_a_parked_one():
    store = Store()
    revenue = _row("rev", "us-gaap:Revenues", path="001")
    shown = _member("shown", "country:US", "001.003.001", "us-gaap:Revenues")
    parked = _member("a", "country:US", "404", "us-gaap:Revenues")
    store.load("annual", revenue, shown)
    known = store.line("annual", "shown")
    store.delete_stock()

    store.load("annual", revenue, parked, shown)

    assert store.line("annual", "shown") == known != store.line("annual", "a")


def test_two_parked_members_do_not_share_out_one_line_without_a_link():
    store = Store()
    totals = (
        _row("rev", "us-gaap:Revenues", path="001"),
        _row("cost", "us-gaap:Costs", path="002"),
    )
    store.load(
        "annual", *totals, _member("eu", "co:EuropeMember", "404", "us-gaap:Costs")
    )
    known = store.line("annual", "eu")
    store.lines[known]["breakdown_of"] = None
    store.delete_stock()

    store.load(
        "annual",
        *totals,
        _member("r", "co:EuropeMember", "404", "us-gaap:Revenues"),
        _member("c", "co:EuropeMember", "404", "us-gaap:Costs"),
    )

    assert known not in (store.line("annual", "r"), store.line("annual", "c"))


def test_a_grouping_header_belongs_to_its_parent():
    store = Store()
    store.load(
        "annual",
        _row("h1", "custom:ByProduct", path="001.001"),
        _row("h2", "custom:ByProduct", path="002.001"),
        _row("rev", "us-gaap:Revenues", path="001"),
        _row("cost", "us-gaap:Costs", path="002"),
    )

    ids = {store.line("annual", r) for r in ("h1", "h2", "rev", "cost")}
    assert len(ids) == 4
    assert store.lines[store.line("annual", "h1")]["breakdown_of"] == store.line(
        "annual", "rev"
    )
    assert store.lines[store.line("annual", "h2")]["breakdown_of"] == store.line(
        "annual", "cost"
    )


def test_a_row_an_admin_hid_comes_back_hidden_only_in_that_cadence():
    store = Store()
    store.load("annual", _row("a", "co:Note"))
    store.load("quarterly", _row("q", "co:Note"))
    store.lines["L1"]["hidden"] = {"annual": True, "quarterly": False}
    store.delete_stock()

    store.load("annual", _row("a2", "co:Note"))
    store.load("quarterly", _row("q2", "co:Note"))

    assert store.rows["annual"]["a2"]["hide"] is True
    assert "hide" not in store.rows["quarterly"]["q2"]


def test_an_admin_merge_survives_a_reload():
    store = Store()
    store.load("annual", _row("a", "co:Sales"), _row("b", "co:NetSales"))
    sales, net_sales = store.line("annual", "a"), store.line("annual", "b")
    assert store.lines[sales]["merged_into"] is None
    store.lines[net_sales]["merged_into"] = {"line_id": sales, "by": "admin"}
    store.lines[sales]["concepts"].append("co:NetSales")
    store.delete_stock()

    store.load("annual", _row("n", "co:NetSales"))

    row = store.rows["annual"]["n"]
    assert row["line_id"] == sales
    assert "merged_line_ids" not in row
    assert "aliases" not in row
    # single-value merged_into applies to both cadences
    store.load("quarterly", _row("q", "co:NetSales"))
    assert store.line("quarterly", "q") == sales


def test_a_merged_line_is_never_given_to_a_second_row():
    store = Store()
    store.load("annual", _row("a", "co:Sales"), _row("b", "co:NetSales"))
    sales, gone = store.line("annual", "a"), store.line("annual", "b")
    store.lines[gone]["merged_into"] = {"line_id": sales, "by": "admin"}
    del store.rows["annual"]["b"]

    store.load("annual", _row("n", "co:NetSales"))

    assert store.line("annual", "n") not in (sales, gone)


def test_a_load_merged_line_clears_when_it_has_a_row_of_its_own():
    store = Store()
    store.load("annual", _row("a", "co:Sales"), _row("b", "co:NetSales"))
    sales, gone = store.line("annual", "a"), store.line("annual", "b")
    store.lines[gone]["merged_into"] = {"line_id": sales, "by": "load"}

    store.load("annual", _row("b", "co:NetSales", line_id=gone))

    assert store.lines[gone]["merged_into"] is None


def test_an_unknown_cadence_is_an_error():
    with pytest.raises(ValueError, match="cadence"):
        plan_lines([], [], "monthly")


def test_equivalent_fasb_tags_share_one_line_across_cadences():
    store = Store()
    # PLTR pattern: Q3 10-Q reports IncludingAssessedTax first, then FY 10-K reports ExcludingAssessedTax
    store.load(
        "quarterly",
        _row("q_rev", "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax"),
    )
    store.load(
        "annual",
        _row("a_rev", "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"),
    )

    assert store.line("annual", "a_rev") == store.line("quarterly", "q_rev")
    lid = store.line("annual", "a_rev")
    assert set(store.lines[lid]["concepts"]) == {
        "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
    }


def test_reconcile_cadence_lines_unifies_delayed_custom_tag_switch():
    from gotham.domain.concepts.company_line import reconcile_cadence_lines

    store = Store()
    store.load("quarterly", _row("q_rev", "co:OldCustomRev"))
    store.load("annual", _row("a_rev", "co:NewCustomRev"))
    q_lid = store.line("quarterly", "q_rev")
    a_lid = store.line("annual", "a_rev")
    assert q_lid != a_lid

    # Later 10-Q renames the quarterly row to co:NewCustomRev
    store.rows["quarterly"]["q_rev"]["concept"] = "co:NewCustomRev"
    store.lines[q_lid]["concepts"].append("co:NewCustomRev")

    rec = reconcile_cadence_lines(
        store.rows["annual"].values(),
        store.rows["quarterly"].values(),
        store.lines.values(),
    )
    assert rec.rows == {"q_rev": {"line_id": a_lid}}
    assert rec.lines[q_lid]["merged_into"]["line_id"] == a_lid
    assert set(rec.lines[a_lid]["concepts"]) == {"co:OldCustomRev", "co:NewCustomRev"}


def test_dimensional_slice_unifies_across_different_synthetic_custom_headers():
    from gotham.domain.concepts.company_line import reconcile_cadence_lines

    store = Store()
    # PLTR pattern: ShareBasedCompensation breakdown member pltr:GrowthUnitsMember
    # has synthetic header custom:ShareBasedCompensationSegmentSegmentation in 10-Q
    # vs custom:ShareBasedCompensationAwardTypeSegmentation in 10-K.
    store.load(
        "quarterly",
        _row("q_sbc", "us-gaap:ShareBasedCompensation", path="001"),
        _row(
            "q_gu",
            "pltr:GrowthUnitsMember",
            path="001.001.001",
            dimension_concept=True,
            dimension_signature="AwardType=own:growthunitsmember",
            parent_header="custom:ShareBasedCompensationSegmentSegmentation",
        ),
    )
    store.load(
        "annual",
        _row("a_sbc", "us-gaap:ShareBasedCompensation", path="001"),
        _row(
            "a_gu",
            "pltr:GrowthUnitsMember",
            path="001.001.001",
            dimension_concept=True,
            dimension_signature="AwardType=own:growthunitsmember",
            parent_header="custom:ShareBasedCompensationAwardTypeSegmentation",
        ),
    )

    assert store.line("annual", "a_gu") == store.line("quarterly", "q_gu")

    # Also verify reconcile_cadence_lines unifies pre-existing split lines
    store2 = Store()
    store2.rows["annual"] = {
        "a_sbc": _row(
            "a_sbc", "us-gaap:ShareBasedCompensation", path="001", line_id="L_sbc"
        ),
        "a_gu": _row(
            "a_gu",
            "pltr:GrowthUnitsMember",
            path="001.001.001",
            dimension_concept=True,
            line_id="L_a_gu",
        ),
    }
    store2.rows["quarterly"] = {
        "q_sbc": _row(
            "q_sbc", "us-gaap:ShareBasedCompensation", path="001", line_id="L_sbc"
        ),
        "q_gu": _row(
            "q_gu",
            "pltr:GrowthUnitsMember",
            path="001.001.001",
            dimension_concept=True,
            line_id="L_q_gu",
        ),
    }
    store2.lines = {
        "L_sbc": {
            "line_id": "L_sbc",
            "cik": "1",
            "statement_type": "income",
            "dimension": False,
            "concepts": ["us-gaap:ShareBasedCompensation"],
            "breakdown_of": None,
            "header": None,
            "slice": None,
            "hidden": {"annual": False, "quarterly": False},
            "merged_into": None,
            "first_period": {"annual": "2021-12-31", "quarterly": "2020-09-30"},
        },
        "L_a_gu": {
            "line_id": "L_a_gu",
            "cik": "1",
            "statement_type": "income",
            "dimension": True,
            "concepts": ["pltr:GrowthUnitsMember"],
            "breakdown_of": "L_sbc",
            "header": "custom:ShareBasedCompensationAwardTypeSegmentation",
            "slice": "awardtype=own:growthunitsmember",
            "hidden": {"annual": False, "quarterly": False},
            "merged_into": None,
            "first_period": {"annual": "2021-12-31", "quarterly": None},
        },
        "L_q_gu": {
            "line_id": "L_q_gu",
            "cik": "1",
            "statement_type": "income",
            "dimension": True,
            "concepts": ["pltr:GrowthUnitsMember"],
            "breakdown_of": "L_sbc",
            "header": "custom:ShareBasedCompensationSegmentSegmentation",
            "slice": "awardtype=own:growthunitsmember",
            "hidden": {"annual": False, "quarterly": False},
            "merged_into": None,
            "first_period": {"annual": None, "quarterly": "2020-09-30"},
        },
    }
    rec = reconcile_cadence_lines(
        store2.rows["annual"].values(),
        store2.rows["quarterly"].values(),
        store2.lines.values(),
    )
    assert rec.rows == {"q_gu": {"line_id": "L_a_gu"}}
    assert rec.lines["L_q_gu"]["merged_into"]["line_id"] == "L_a_gu"
    assert rec.lines["L_a_gu"]["first_period"] == {
        "annual": "2021-12-31",
        "quarterly": "2020-09-30",
    }
