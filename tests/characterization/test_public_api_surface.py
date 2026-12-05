"""Characterization: the public Python API other code depends on.

For each module below, pin the public names, function/method signatures and
TypedDict keys.  A refactor that renames, removes or re-signatures something
shows up as a golden diff, so the change is deliberate and reviewed.
(Behavior is covered by the other characterization tests.)

Stage 3 moves (tests/support/moves.py) are invisible here: moved code is
described under its old module names, and names cut out of a module that
re-exports them still count as that module's surface. So a move gives no
golden diff; only a real API change does. S3.17 re-keys the goldens.
"""

from __future__ import annotations

import importlib
import inspect
import re
import typing_extensions

import pytest

from tests.support.golden import assert_golden_json
from tests.support.moves import old_names

MODULES = [
    # shared layers
    "cli.forms",
    "utilities.helpers.period_utils",
    "utilities.sec_rate_limiter",
    "api.sec_client",
    "db.redis.queue",
    "shared.hooks",
    "shared.sec_html_sign",
    "shared.guidance",
    "shared.guidance_store",
    "shared.run_report",
    "shared.company_profile",
    "core.processors.q4_calculator",
    "core.processors.derived_concepts",
    # normalization package
    "data_normalization_service.services.normalization_service",
    "data_normalization_service.services.quarterly_service",
    "data_normalization_service.database.database",
    # filings agent harness
    "filings_agent.graph",
    "filings_agent.state",
    "filings_agent.llm",
    "filings_agent.agent.loop",
    "filings_agent.decision",
    "filings_agent.recovery",
    "filings_agent.adk.harness",
    "filings_agent.nodes.persist",
    "filings_agent.nodes.hierarchy_agent",
    "filings_agent.tools.hierarchy_tools",
    # earnings agent harness
    "earnings_agents.graph",
    "earnings_agents.state",
    "earnings_agents.llm",
    "earnings_agents.agent.loop",
    "earnings_agents.agent.tools",
    "earnings_agents.agent.memory",
    "earnings_agents.agent.pipeline",
    "earnings_agents.agent.period",
    "earnings_agents.integrations.normalize",
    # workers
    "workers.queue_worker",
    "earnings_agents.cli.worker",
]


def _as_old_names(text: str) -> str:
    """Write module paths of moved code (gotham....) as their old names."""
    names = old_names()
    return re.sub(
        r"\bgotham(?:\.\w+)+",
        lambda m: _old_dotted(m.group(0), names),
        text,
    )


def _old_dotted(dotted: str, names: dict[str, str]) -> str:
    parts = dotted.split(".")
    for cut in range(len(parts), 0, -1):  # longest moved module prefix
        head = ".".join(parts[:cut])
        if head in names:
            return ".".join([names[head], *parts[cut:]])
    return dotted


def _sig(obj) -> str:
    try:
        return _as_old_names(str(inspect.signature(obj)))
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
        defined_in = getattr(obj, "__module__", None)
        if defined_in != mod.__name__ and old_names().get(defined_in) != mod_name:
            continue  # re-exports / imports are pinned where they are defined
        if inspect.isclass(obj):
            out[name] = _describe_class(obj)
        elif callable(obj):
            out[name] = {"kind": "function", "signature": _sig(obj)}
    return out


@pytest.mark.parametrize("mod_name", MODULES)
def test_public_api_surface(mod_name):
    assert_golden_json(f"api/{mod_name}.json", describe_module(mod_name))
