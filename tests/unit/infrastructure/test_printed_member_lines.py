"""A cash flow line whose tag has facts only by member (D-289)."""

from datetime import datetime
from types import SimpleNamespace as NS

from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor
from gotham.infrastructure.xbrl.parser_models import FinancialLineItem

TAG = "us-gaap:RestrictedCashAndCashEquivalents"
AXIS = "us-gaap:BalanceSheetLocationAxis"
NOW, BEFORE = datetime(2023, 4, 1), datetime(2022, 4, 1)


class _Node(NS):
    """A concept: the reader keeps the ones it has seen in a set."""

    __hash__ = object.__hash__


class _Page:
    """The rows of the statement: a table with one axis and its two members."""

    def __init__(self):
        self.nodes = {n: _Node(qname=n) for n in (AXIS, "x:Domain", "x:A", "x:B", TAG)}
        self.links = [("x:Table", AXIS), (AXIS, "x:Domain")]
        self.links += [("x:Domain", "x:A"), ("x:Domain", "x:B")]

    @property
    def modelRelationships(self):
        return [NS(toModelObject=self.nodes[to]) for _, to in self.links]

    def toModelObject(self, node):
        return []

    def fromModelObject(self, node):
        return [
            NS(toModelObject=self.nodes[to]) for a, to in self.links if a == node.qname
        ]


def _fact(member, value, day):
    dims = {AXIS: NS(memberQname=member)} if member else {}
    context = NS(qnameDims=dims, isInstantPeriod=True, instantDatetime=day, period=day)
    return NS(context=context, xValue=value, effectiveValue=f"{value:,}")


def _line(facts, *, monetary=True):
    earlier = [
        {
            "concept": TAG,
            "label": "Restricted cash",
            "value": float(f.xValue),
            "context_id": "c",
            "fact_id": f"f{f.xValue}",
            "decimals": "-6",
            "unit": "usd",
            "period": str(BEFORE),
            "period_type": "instant",
            "start_date": None,
            "end_date": "2022-03-31",
            "dimension_details": {
                "a": {"axis_qname": AXIS, "member_qname": dim.memberQname}
            },
        }
        for f in facts
        if f.context.instantDatetime == BEFORE
        for dim in f.context.qnameDims.values()
    ]
    item = FinancialLineItem(
        concept_name=TAG,
        label="Restricted cash",
        value=224.0,
        context_id="c",
        unit_id="usd",
        period=str(NOW),
        level=1,
        order=1.0,
        abstract=False,
        fact_id="f224",
        comparative_dimensional_facts=earlier,
    )
    concept = NS(qname=TAG, isMonetary=monetary)
    FlexibleXBRLExtractor._add_up_printed_members(
        FlexibleXBRLExtractor.__new__(FlexibleXBRLExtractor),
        item,
        concept,
        facts,
        _Page(),
    )
    return item


FACTS = [
    _fact("x:A", 224, NOW),
    _fact("x:B", 645, NOW),
    _fact("x:A", 100, BEFORE),
    _fact("x:B", 367, BEFORE),
]


def test_the_line_is_the_sum_of_the_members_on_the_page():
    item = _line(FACTS)
    assert item.value == 869.0 and item.fact_id is None
    (earlier,) = item.comparative_facts
    assert earlier["value"] == 467.0 and earlier["end_date"] == "2022-03-31"


def test_a_total_in_the_filing_or_a_share_count_is_left_alone():
    assert _line([*FACTS, _fact(None, 224, NOW)]).value == 224.0
    assert _line(FACTS, monetary=False).value == 224.0


def test_the_reader_adds_the_members_up_when_it_builds_the_line(monkeypatch):
    reader = FlexibleXBRLExtractor.__new__(FlexibleXBRLExtractor)
    for name, result in (
        ("_extract_dimensional_facts_comprehensive", []),
        ("_harvest_sibling_revenue_cost_dimensions", []),
        ("_extract_calculations", {}),
    ):
        monkeypatch.setattr(reader, name, lambda *_, result=result: result)
    page = _Page()
    concept = page.nodes[TAG]
    concept.isMonetary, concept.name = True, TAG
    for fact in FACTS:
        fact.concept, fact.contextID = concept, "c"
        fact.unit, fact.unitID, fact.decimals = object(), "usd", "-6"
    monkeypatch.setattr(reader, "_select_best_primary_fact", lambda facts: facts[0])
    line = reader._build_hierarchy_tree(NS(facts=FACTS), concept, page)
    assert line.value == 869.0
