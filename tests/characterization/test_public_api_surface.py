"""Characterization: the public Python API other code depends on.

For each module below, pin the public names, function/method signatures and
TypedDict keys.  A refactor that renames, removes or re-signatures something
shows up as a golden diff, so the change is deliberate and reviewed.
(Behavior is covered by the other characterization tests.)

Re-keyed to ``gotham.*`` module paths in S3.17 (content preserved).
"""

from __future__ import annotations

import importlib
import inspect
import typing_extensions

import pytest

from tests.support.golden import assert_golden_json

MODULES = [
    # domain & infrastructure
    "gotham.domain.forms",
    "gotham.domain.periods.fiscal",
    "gotham.domain.earnings.period",
    "gotham.domain.concepts.derived",
    "gotham.domain.concepts.segmentation",
    "gotham.domain.filings.decision",
    "gotham.domain.filings.sec_identity",
    "gotham.domain.statements.derivation",
    "gotham.domain.earnings.scale",
    "gotham.infrastructure.documents.http_gateway",
    "gotham.infrastructure.observability.jsonl_session_service",
    "gotham.infrastructure.sec.rate_limiter",
    "gotham.infrastructure.sec.submissions",
    "gotham.infrastructure.storage.redis.queue",
    "gotham.infrastructure.storage.mongo.guidance_store",
    "gotham.infrastructure.storage.mongo.normalization_repos",
    "gotham.infrastructure.storage.mongo.earnings_values",
    "gotham.infrastructure.verification.sec_html_gate",
    "gotham.infrastructure.llm.factory",
    # harness
    "gotham.harness.models.registry",
    "gotham.harness.tracing.hooks",
    "gotham.harness.tracing.progress",
    "gotham.harness.tracing.status",
    "gotham.harness.loop.filings_loop",
    "gotham.harness.loop.earnings_loop",
    "gotham.harness.orchestration.recovery",
    "gotham.harness.orchestration.workflow",
    # application — shared & normalization
    "gotham.application.guidance.extraction",
    "gotham.application.guidance.node",
    "gotham.application.runtime",
    "gotham.application.earnings.runtime",
    "gotham.application.filings.runtime",
    "gotham.application.normalization.runtime",
    "gotham.application.normalization.service_base",
    "gotham.application.normalization.service_bundle",
    "gotham.application.normalization.service_persist",
    "gotham.application.normalization.service_concepts",
    "gotham.application.normalization.service_dimensions",
    "gotham.application.normalization.service_segments",
    "gotham.application.normalization.service_values",
    "gotham.application.normalization.service_restatement",
    "gotham.application.sec_sources",
    "gotham.infrastructure.verification.sec_sources",
    "gotham.infrastructure.documents.filing_documents",
    "gotham.harness.loop.model",
    "gotham.application.reporting.run_report",
    "gotham.application.company_profile.agent",
    "gotham.application.xbrl_ingest.q4",
    "gotham.application.normalization.service",
    "gotham.application.normalization.quarterly",
    # application — filings
    "gotham.application.filings.pipeline",
    "gotham.application.filings.state",
    "gotham.application.filings.steps.persist",
    "gotham.application.filings.steps.hierarchy",
    "gotham.application.filings.tools.hierarchy",
    # application — earnings
    "gotham.application.earnings.pipeline",
    "gotham.application.earnings.state",
    "gotham.application.earnings.tools",
    "gotham.application.earnings.memory",
    "gotham.application.earnings.agents.extraction",
    "gotham.application.earnings.agents.period",
    # interface — workers
    "gotham.interface.workers.xbrl_worker",
    "gotham.interface.workers.earnings_worker",
]


def _sig(obj) -> str:
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return "<no signature>"


def _describe_class(cls) -> dict:
    out: dict = {"kind": "class"}
    if typing_extensions.is_typeddict(cls):
        out["kind"] = "TypedDict"
        # Annotations are strings (``from __future__ import annotations``), so
        # NotRequired is not resolved; pin the key set only.
        out["keys"] = sorted(cls.__annotations__)
        return out
    out["init"] = _sig(cls)
    methods = {}
    for name, member in sorted(vars(cls).items()):
        if name.startswith("_"):
            continue
        fn = (
            member.__func__
            if isinstance(member, (staticmethod, classmethod))
            else member
        )
        if callable(fn):
            methods[name] = _sig(fn)
    out["methods"] = methods
    return out


def describe_module(mod_name: str) -> dict:
    mod = importlib.import_module(mod_name)
    out: dict = {}
    for name, obj in sorted(vars(mod).items()):
        if name.startswith("_"):
            continue
        if getattr(obj, "__module__", None) != mod.__name__:
            continue  # re-exports / imports are pinned where they are defined
        if inspect.isclass(obj):
            out[name] = _describe_class(obj)
        elif callable(obj):
            out[name] = {"kind": "function", "signature": _sig(obj)}
    return out


@pytest.mark.parametrize("mod_name", MODULES)
def test_public_api_surface(mod_name):
    assert_golden_json(f"api/{mod_name}.json", describe_module(mod_name))
