"""Tests for newly introduced agentic tools and validators.

Verifies:
- coverage validator catches missing mandatory concepts (e.g. revenue)
- cross-statement consistency validator catches Net Income discrepancies
- classification validator validates statement concepts
- filing & reconciliation tools execute cleanly
"""

from datetime import datetime, timezone
from bson import ObjectId

from gotham.domain.statements.models import StatementBundle
from gotham.domain.filings.validation.coverage import check_coverage
from gotham.domain.filings.validation.cross_statement import (
    check_cross_statement_consistency,
)
from gotham.application.filings.tools.xbrl import (
    validate_statement_classification_logic,
)


def _make_bundle(statement_type, concepts):
    return StatementBundle(
        company_cik="0000320193",
        statement_type=statement_type,
        form_type="10-K",
        reporting_period={"end_date": "2024-12-31", "fiscal_year": 2024},
        created_at=datetime.now(tz=timezone.utc),
        statement_id=ObjectId(),
        filing_id=ObjectId(),
        concepts=concepts,
    )


def test_coverage_validator_missing_revenue():
    # Bundle with no revenue item
    bundle = _make_bundle(
        "income",
        [{"concept": "us-gaap:GeneralAndAdministrativeExpense", "value": 5000}],
    )
    findings = check_coverage(bundle)
    assert len(findings) == 1
    assert findings[0].type == "missing_mandatory_concept"
    assert findings[0].severity == "high"


def test_coverage_validator_with_revenue():
    bundle = _make_bundle("income", [{"concept": "us-gaap:Revenues", "value": 100000}])
    findings = check_coverage(bundle)
    assert findings == []


def test_cross_statement_consistency_matching():
    inc_bundle = _make_bundle(
        "income",
        [
            {
                "concept": "us-gaap:NetIncomeLoss",
                "value": 50000,
                "period": "2024-01-01 to 2024-12-31",
            }
        ],
    )
    cf_bundle = _make_bundle(
        "cash_flow",
        [
            {
                "concept": "us-gaap:NetIncomeLoss",
                "value": 50000,
                "period": "2024-01-01 to 2024-12-31",
            }
        ],
    )
    findings = check_cross_statement_consistency([inc_bundle, cf_bundle])
    assert findings == []


def test_income_available_to_common_is_not_net_income():
    """Earnings per share use another figure; it must not stand in for net income."""
    period = "2024-01-01 to 2024-12-31"

    def item(concept, value):
        return {"concept": concept, "value": value, "period": period}

    income = _make_bundle(
        "income",
        [
            item("us-gaap:NetIncomeLoss", 50000),
            item("us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic", 49000),
        ],
    )
    cash = _make_bundle("cash_flow", [item("us-gaap:NetIncomeLoss", 50000)])
    assert check_cross_statement_consistency([income, cash]) == []


def test_cross_statement_consistency_mismatch():
    inc_bundle = _make_bundle(
        "income",
        [
            {
                "concept": "us-gaap:NetIncomeLoss",
                "value": 50000,
                "period": "2024-01-01 to 2024-12-31",
            }
        ],
    )
    cf_bundle = _make_bundle(
        "cash_flow",
        [
            {
                "concept": "us-gaap:NetIncomeLoss",
                "value": 40000,
                "period": "2024-01-01 to 2024-12-31",
            }
        ],
    )
    findings = check_cross_statement_consistency([inc_bundle, cf_bundle])
    assert len(findings) == 1
    assert findings[0].type == "cross_statement_math_mismatch"
    assert findings[0].severity == "high"


def test_statement_classification_logic():
    res = validate_statement_classification_logic(
        "income", [{"concept": "us-gaap:Revenues", "value": 1000}]
    )
    assert res["valid"] is True

    bad_res = validate_statement_classification_logic(
        "income", [{"concept": "us-gaap:SomeOtherItem", "value": 1000}]
    )
    assert bad_res["valid"] is False
    assert "No revenue" in bad_res["reason"]


def test_structure_validator_flags_orphan_hierarchy_path():
    """A row whose parent path has no owning row is flagged (advisory, non-blocking
    to ensure database persistence is never halted)."""
    from gotham.domain.filings.validation.structure import check_structure

    bundle = _make_bundle(
        "income",
        [
            {
                "concept": "us-gaap:Revenues",
                "value": 100.0,
                "path": "001",
                "order_key": "a",
            },
        ],
    )
    # Member nested under a header path (001.001) that no row owns.
    bundle.dimensional_concepts = [
        {
            "concept": "aapl:IPhoneMember",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.001",
            "order_key": "a",
        },
    ]
    findings = check_structure(bundle)
    assert any(f.type == "orphan_hierarchy_path" for f in findings)
    assert not any(
        f.type == "orphan_hierarchy_path" and f.is_blocking for f in findings
    )


def test_structure_validator_accepts_a_complete_tree():
    from gotham.domain.filings.validation.structure import check_structure

    bundle = _make_bundle(
        "income",
        [
            {
                "concept": "us-gaap:Revenues",
                "value": 100.0,
                "path": "001",
                "order_key": "a",
            },
        ],
    )
    bundle.abstract_concepts = [
        {
            "concept": "custom:ProductSegmentation",
            "abstract": True,
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001",
            "order_key": "a",
        },
    ]
    bundle.dimensional_concepts = [
        {
            "concept": "aapl:IPhoneMember",
            "parent_concept": "us-gaap:Revenues",
            "path": "001.001.001",
            "order_key": "a",
        },
    ]
    findings = check_structure(bundle)
    assert not any(f.type == "orphan_hierarchy_path" for f in findings)
