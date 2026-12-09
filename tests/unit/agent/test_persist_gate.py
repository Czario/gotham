"""P3 — the persist gate (STRICT_ACCURACY).

Verifies the graph refuses to write a filing that has unresolved high-severity
validation findings, still records the report, and that the gate is bypassable
(``STRICT_ACCURACY=0``) and scoped (medium findings and absence-only finding
types never block).
"""

from datetime import datetime, timezone

import pytest
from bson import ObjectId

from gotham.domain.statements.models import StatementBundle
from gotham.application.filings.pipeline import build_filing_graph
from gotham.application.filings.state import new_state
from gotham.domain.filings.validation.findings import blocking_findings


# ── factories ───────────────────────────────────────────────────────────────


def _item(concept, value, **overrides):
    base = {
        "concept": concept,
        "label": concept,
        "value": value,
        "fact_id": f"{concept}-{value}",
        "context_id": "period",
        "period": "2024-01-01 00:00:00 to 2024-12-31 00:00:00",
        "level": 1,
        "order": 1,
        "abstract": False,
        "path": "001",
        "order_key": "a",
    }
    base.update(overrides)
    return base


def _bundle(items):
    return StatementBundle(
        company_cik="0000320193",
        statement_type="income",
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31", "fiscal_year": 2024},
        created_at=datetime.now(tz=timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=list(items),
    )


def _income_items(gp=600_000):
    return [
        _item("us-gaap:Revenues", 1_000_000, path="001", order_key="a"),
        _item("us-gaap:CostOfRevenue", 400_000, path="002", order_key="b"),
        _item("us-gaap:GrossProfit", gp, path="003", order_key="c"),
    ]


class _FakeNormService:
    """Returns one pre-built bundle per statement doc and records writes."""

    def __init__(self, bundles):
        self._bundles = list(bundles)
        self._index = 0
        self.persist_calls = []

    def normalize_statement_to_bundle(self, statement_doc, filing_doc, company_doc):
        bundle = self._bundles[self._index]
        self._index += 1
        return bundle

    def persist_statement_bundle(self, bundle, *, enforce_allowed_types=True, **kwargs):
        self.persist_calls.append(bundle)
        return True


class _FakeReportStore:
    def __init__(self):
        self.saved = []
        self.decisions = []

    def save(self, report):
        self.saved.append(report)

    def update_decision(self, cik, accession_number, form_type, decision):
        self.decisions.append(decision)


def _state():
    state = new_state(
        cik="0000320193",
        ticker="AAPL",
        form_type="10-K",
        accession_number="acc-1",
        statement_docs=[{"statement_type": "income"}],
        filing_doc={"form_type": "10-K"},
        company_doc={"cik": "0000320193"},
    )
    cells = [
        ("us-gaap:Revenues", 1_000_000),
        ("us-gaap:CostOfRevenue", 400_000),
        ("us-gaap:GrossProfit", 600_000),
        ("us-gaap:GrossProfit", 999_999),
    ]
    state["html_text"] = (
        (
            '<xbrli:context id="period"><xbrli:period>'
            "<xbrli:startDate>2024-01-01</xbrli:startDate>"
            "<xbrli:endDate>2024-12-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context><table>"
        )
        + "".join(
            f'<tr><td><ix:nonFraction id="{concept}-{value}" '
            f'name="{concept}" contextRef="period">{value}</ix:nonFraction></td></tr>'
            for concept, value in cells
        )
        + "</table>"
    )
    return state


# ── gate behaviour ──────────────────────────────────────────────────────────


def test_gate_refuses_filing_with_high_finding(monkeypatch):
    import gotham.infrastructure.config.filings as cfg

    monkeypatch.setattr(cfg, "STRICT_ACCURACY", True)  # strict gate under test
    svc = _FakeNormService([_bundle(_income_items(gp=999_999))])
    store = _FakeReportStore()
    graph = build_filing_graph(svc, report_store=store)

    final = graph.invoke(_state())

    # The agent's explicit decision is "write nothing" — a skip, not a failure.
    assert final["status"] == "skipped"
    assert final["decision"]["action"] == "skip"
    assert final["decision"]["decided_by"] == "policy"
    assert svc.persist_calls == []  # nothing written
    assert final["validation_report"]["status"] == "fail"
    # The report (and the decision) are recorded even though nothing was written.
    assert len(store.saved) >= 1
    assert store.saved[-1].status == "fail"
    assert store.decisions and store.decisions[-1]["action"] == "skip"


def test_gate_allows_clean_filing(hierarchy_router):
    svc = _FakeNormService([_bundle(_income_items())])
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "saved"
    assert len(svc.persist_calls) == 1
    assert final["persist_receipt"]["blocking_findings"] == 0


def test_gate_allows_medium_findings_only(hierarchy_router):
    items = _income_items()
    items[0]["path"] = None
    items[0]["order_key"] = None  # medium: missing_hierarchy_path
    svc = _FakeNormService([_bundle(items)])
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "saved"
    # The hierarchy node repairs the missing path/order before the final
    # validation, so the persisted report is clean.
    assert final["validation_report"]["status"] == "pass"
    assert len(svc.persist_calls) == 1


def test_gate_can_be_disabled(hierarchy_router, monkeypatch):
    import gotham.infrastructure.config.filings as cfg

    monkeypatch.setattr(cfg, "STRICT_ACCURACY", False)

    svc = _FakeNormService([_bundle(_income_items(gp=999_999))])
    graph = build_filing_graph(svc)

    final = graph.invoke(_state())

    assert final["status"] == "saved"
    assert len(svc.persist_calls) == 1
    # report still records the failure, it just does not block
    assert final["validation_report"]["status"] == "fail"


def test_absence_only_high_findings_never_block():
    assert (
        blocking_findings(
            [
                {"type": "missing_concept", "severity": "high", "message": "absent"},
                {"type": "empty_statement", "severity": "high", "message": "empty"},
            ]
        )
        == []
    )


def test_graph_runs_normalize_then_validate_then_persist(hierarchy_router):
    """Ordering: validate must complete before persist writes."""
    events = []

    class _Svc(_FakeNormService):
        def normalize_statement_to_bundle(self, *a, **k):
            events.append("normalize")
            return super().normalize_statement_to_bundle(*a, **k)

        def persist_statement_bundle(self, bundle, **k):
            events.append("persist")
            return super().persist_statement_bundle(bundle, **k)

    class _Store:
        def save(self, report):
            events.append("validate-report")

    svc = _Svc([_bundle(_income_items())])
    graph = build_filing_graph(svc, report_store=_Store())
    final = graph.invoke(_state())

    assert final["status"] == "saved"
    assert events == ["normalize", "validate-report", "validate-report", "persist"]


@pytest.fixture
def strict_gate(monkeypatch):
    """The gate before D-170: unverified values are withheld."""
    import gotham.infrastructure.config.filings as config

    monkeypatch.setattr(config, "SAVE_UNVERIFIED_VALUES", False)


def test_non_inline_xbrl_filing_skips_before_any_llm_call(strict_gate):
    """An XBRL-extracted filing (items carry fact_id) whose HTML lacks any
    <ix:nonFraction> tags short-circuits in normalize_bundle before guidance,
    breakdown recovery, or hierarchy LLMs run."""

    class _BoomLLM:
        def bind_tools(self, _tools):
            raise AssertionError("LLM must not run on non-inline-XBRL filings")

    svc = _FakeNormService([_bundle(_income_items())])
    state = _state()
    state["html_text"] = (
        "<html><body><table>"
        "<tr><td>Revenue</td><td>1,000,000</td></tr>"
        "<tr><td>Cost of revenue</td><td>400,000</td></tr>"
        "<tr><td>Gross profit</td><td>600,000</td></tr>"
        "</table></body></html>"
    )
    graph = build_filing_graph(
        svc,
        review_chat_llm=_BoomLLM(),
        guidance_chat_llm=_BoomLLM(),
        decision_chat_llm=_BoomLLM(),
    )
    final = graph.invoke(state)

    assert final["status"] == "skipped"
    assert final["error"] == "not verifiable: no inline XBRL"
    assert final["decision"] == {
        "action": "skip",
        "decided_by": "policy",
        "reason": "not verifiable: no inline XBRL",
    }
    assert svc.persist_calls == []


def test_html_extracted_bundle_without_fact_ids_is_not_skipped_by_ixbrl_precheck():
    """HTML-extracted items (no fact_id) verify via SH-1 rendered cells, so
    plain HTML without <ix:nonFraction> must not be short-circuited in normalize."""
    from gotham.application.filings.steps.normalize import make_normalize_node

    html_items = [
        _item("us-gaap:Revenues", 1_000_000, fact_id=None),
        _item("us-gaap:CostOfRevenue", 400_000, fact_id=None),
    ]
    svc = _FakeNormService([_bundle(html_items)])
    state = _state()
    state["html_text"] = (
        "<html><body><table><tr><td>Revenue</td><td>1,000,000</td></tr></table></body></html>"
    )
    out = make_normalize_node(svc)(state)

    assert out["status"] == "normalized"


def test_normalize_precheck_reads_cached_html_dir_and_checks_dimensional_fact_ids(
    monkeypatch, strict_gate
):
    """Covers _bundles_require_inline_xbrl dimensional_facts loop and
    _load_html_for_precheck reading cached HTML via sec_sources()."""
    from types import SimpleNamespace
    from gotham.application.filings.steps.normalize import make_normalize_node
    import gotham.application.filings.steps.normalize as norm_mod

    fake_src = SimpleNamespace(
        build_sec_presentation_snapshot=lambda **k: None,
        find_local_html=lambda acc, ticker="", html_dir=None: "/tmp/fake.html",
        read_html_file=lambda p, max_bytes=None: (
            "<html><table><tr><td>100</td></tr></table></html>"
        ),
    )
    monkeypatch.setattr(norm_mod, "sec_sources", lambda: fake_src)

    items = [
        _item(
            "us-gaap:Revenues",
            100.0,
            dimensional_facts=[
                {"value": 60.0, "fact_id": "df-1"},
                {"value": 40.0, "fact_id": "df-2"},
            ],
        )
    ]
    svc = _FakeNormService([_bundle(items)])
    state = _state()
    state["html_text"] = None
    state["html_dir"] = "/tmp"
    out = make_normalize_node(svc)(state)

    assert out["status"] == "skipped"
    assert out["error"] == "not verifiable: no inline XBRL"
