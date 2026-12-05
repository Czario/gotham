"""Architecture rules that import-linter cannot express (AGENTS.md, "Layers").

Import directions and forbidden libraries per layer are checked by
import-linter (`.importlinter`, `make lint-imports`). This file checks three
rules by reading the AST of every module under ``src/gotham``:

1. Provider SDKs are imported only in ``gotham/infrastructure/llm/``.
   (``google.genai.types`` is allowed everywhere above the domain: it is ADK's
   neutral message type, not a model call.)
2. Environment variables are read only in ``gotham/interface/`` and
   ``gotham/infrastructure/config/``.
3. Model-facing prompts are built only in ``gotham/harness/context/``:
   no ``LlmAgent(instruction=...)``, ``SystemMessage(...)`` or
   ``{"role": "system", ...}`` anywhere else.

``TEMPORARY_EXCEPTIONS`` is a ratchet. A Stage 3 move may add the moved file
here in the same commit, only for code that already broke the rule before the
move. Stage 4 steps C1/C12 (environment) and C5/C7 (providers, prompts) remove
them, and Stage 7 requires the dict to be empty.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "gotham"

PROVIDER_SDKS = (
    "litellm",
    "openai",
    "anthropic",
    "ollama",
    "groq",
    "langchain_openai",
    "langchain_ollama",
    "langchain_google_genai",
    "langchain_anthropic",
    "langchain_groq",
    "google.generativeai",
    "google.genai",
)
ALLOWED_SDK_SUBMODULES = ("google.genai.types",)
ENV_MODULES = ("dotenv",)

SDK_ZONE = ("infrastructure/llm/",)
ENV_ZONE = ("interface/", "infrastructure/config/")
PROMPT_ZONE = ("harness/context/",)

# path relative to src/gotham -> {rule: reason}. Must be empty after Stage 4.
TEMPORARY_EXCEPTIONS: dict[str, dict[str, str]] = {
    # S3.6 moves: env reads that predate the move; C1 (Settings) removes them.
    "infrastructure/documents/mda.py": {
        "env": "S3.6 move; load_dotenv + SEC_HTML_DOWNLOAD_PATH/SEC_NO_DOWNLOAD_HTML -> C1"
    },
    "infrastructure/sec/edgar.py": {
        "env": "S3.6 move; SIXK_REPORT_BODY_MIN_KB, EDGAR_RATE_LIMIT at import -> C1"
    },
    "infrastructure/sec/ticker_resolver.py": {
        "env": "S3.6 move; MONGODB_URI/DATABASE_NAME for the CIK cache -> C1/C4"
    },
    # S3.9 moves: env reads that predate the move; C1/C8 removes them.
    "infrastructure/observability/audit_log.py": {
        "env": "S3.9 move; AGENT_AUDIT_LOG/AGENT_STATE_DIR/AGENT_AUDIT_ENABLED -> C1"
    },
    "infrastructure/observability/session_ledger.py": {
        "env": "S3.9 move; AGENT_STATE_DIR/AGENT_SESSION_FILE -> C1/C8"
    },
    # S3.10 moves: SystemMessage construction in legacy ReAct loops; C7 removes them.
    "harness/loop/earnings_loop.py": {
        "prompt": "S3.10 move; SystemMessage(...) in legacy ReAct loop -> C7"
    },
    "harness/loop/filings_loop.py": {
        "prompt": "S3.10 move; SystemMessage(...) in legacy ReAct loop -> C7"
    },
    # S3.11 moves: env reads that predate the move; C1/C3 removes them.
    "application/normalization/restatements/backfill.py": {
        "env": "S3.11 move; SEC_HTML_DOWNLOAD_PATH -> C1"
    },
    "application/normalization/restatements/evidence.py": {
        "env": "S3.11 move; SEC_USER_AGENT / RESTATEMENT_EVIDENCE_LLM -> C1/C3"
    },
    # S3.12 moves: env reads that predate the move; C1 removes them.
    "application/filings/steps/xbrl_extract.py": {
        "env": "S3.12 move; SEC_HTML_DOWNLOAD_PATH / SEC_NO_DOWNLOAD_HTML -> C1"
    },
    "application/filings/tools/html_table.py": {
        "env": "S3.12 move; SEC_HTML_DOWNLOAD_PATH / SEC_NO_DOWNLOAD_HTML -> C1"
    },
    # S3.14 moves: env reads that predate the move; C1/C3 removes them.
    "application/company_profile/agent.py": {
        "env": "S3.14 move; SEC_USER_AGENT / COMPANY_PROFILE_LLM -> C1/C3"
    },
}


def _in_zone(rel: str, zone: tuple[str, ...]) -> bool:
    return any(rel.startswith(z) for z in zone)


def _is_sdk(module: str) -> bool:
    if any(
        module == ok or module.startswith(ok + ".") for ok in ALLOWED_SDK_SUBMODULES
    ):
        return False
    return any(module == m or module.startswith(m + ".") for m in PROVIDER_SDKS)


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def violations(rel: str, source: str) -> list[tuple[str, int, str]]:
    """Return ``(rule, line, detail)`` for every rule broken by ``source``.

    ``rel`` is the module path relative to ``src/gotham`` (forward slashes).
    """
    tree = ast.parse(source)
    found: list[tuple[str, int, str]] = []

    for node in ast.walk(tree):
        # rule 1 (provider SDKs) and the import half of rule 2 (dotenv)
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            # `from google.genai import types` is the allowed neutral type module
            if node.module == "google.genai" and all(
                a.name == "types" for a in node.names
            ):
                modules = ["google.genai.types"]
        for mod in modules:
            if _is_sdk(mod) and not _in_zone(rel, SDK_ZONE):
                found.append(("provider-sdk", node.lineno, mod))
                break
            if mod.split(".")[0] in ENV_MODULES and not _in_zone(rel, ENV_ZONE):
                found.append(("env", node.lineno, mod))
                break

        # rule 2: os.environ / os.getenv / getenv
        if not _in_zone(rel, ENV_ZONE):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in ("environ", "getenv", "putenv")
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            ):
                found.append(("env", node.lineno, f"os.{node.attr}"))
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                names = {a.name for a in node.names} & {"environ", "getenv", "putenv"}
                if names:
                    found.append(
                        (
                            "env",
                            node.lineno,
                            f"from os import {', '.join(sorted(names))}",
                        )
                    )

        # rule 3: prompt construction
        if not _in_zone(rel, PROMPT_ZONE):
            if isinstance(node, ast.Call):
                name = _call_name(node.func)
                if name == "SystemMessage":
                    found.append(("prompt", node.lineno, "SystemMessage(...)"))
                elif name in ("LlmAgent", "Agent") and any(
                    k.arg in ("instruction", "global_instruction", "static_instruction")
                    for k in node.keywords
                ):
                    found.append(("prompt", node.lineno, f"{name}(instruction=...)"))
            elif isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values, strict=True):
                    if (
                        isinstance(k, ast.Constant)
                        and k.value == "role"
                        and isinstance(v, ast.Constant)
                        and v.value == "system"
                    ):
                        found.append(("prompt", node.lineno, '{"role": "system"}'))
    return found


def _modules() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


# ── the real check ──────────────────────────────────────────────────────────


def test_src_gotham_exists_with_every_layer():
    for layer in ("domain", "harness", "application", "infrastructure", "interface"):
        assert (SRC / layer / "__init__.py").is_file(), layer
        assert (SRC / layer / "AGENTS.md").is_file(), f"{layer}/AGENTS.md"


def test_gotham_modules_follow_the_layer_rules():
    report = []
    for path in _modules():
        rel = path.relative_to(SRC).as_posix()
        allowed = TEMPORARY_EXCEPTIONS.get(rel, {})
        for rule, line, detail in violations(rel, path.read_text(encoding="utf-8")):
            if rule not in allowed:
                report.append(f"src/gotham/{rel}:{line}: [{rule}] {detail}")
    assert not report, "Layer rules broken (AGENTS.md, 'Layers'):\n" + "\n".join(report)


def test_temporary_exceptions_point_at_real_files_and_still_apply():
    """A stale exception must be deleted: the ratchet only shrinks."""
    stale = []
    for rel, rules in TEMPORARY_EXCEPTIONS.items():
        path = SRC / rel
        if not path.is_file():
            stale.append(f"{rel}: file does not exist")
            continue
        broken = {r for r, _, _ in violations(rel, path.read_text(encoding="utf-8"))}
        stale += [f"{rel}: [{r}] no longer broken" for r in rules if r not in broken]
        assert all(reason.strip() for reason in rules.values()), f"{rel}: give a reason"
    assert not stale, "Remove stale TEMPORARY_EXCEPTIONS entries:\n" + "\n".join(stale)


# ── self-tests of the checker ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("rel", "source", "rule"),
    [
        ("application/x.py", "import litellm", "provider-sdk"),
        (
            "harness/loop/a.py",
            "from langchain_openai import ChatOpenAI",
            "provider-sdk",
        ),
        ("domain/x.py", "from google.genai import Client", "provider-sdk"),
        ("domain/x.py", "import google.generativeai as g", "provider-sdk"),
        ("domain/x.py", "import os\nx = os.environ['A']", "env"),
        ("application/x.py", "import os\nx = os.getenv('A')", "env"),
        ("harness/x.py", "from os import getenv", "env"),
        ("infrastructure/llm/x.py", "from dotenv import load_dotenv", "env"),
        ("application/a.py", "SystemMessage(content='hi')", "prompt"),
        ("application/a.py", "LlmAgent(name='a', instruction='be nice')", "prompt"),
        (
            "infrastructure/llm/a.py",
            "m = [{'role': 'system', 'content': 'x'}]",
            "prompt",
        ),
    ],
)
def test_checker_flags(rel, source, rule):
    assert rule in {r for r, _, _ in violations(rel, source)}


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("infrastructure/llm/x.py", "import litellm\nfrom google.genai import Client"),
        ("harness/loop/a.py", "from google.genai import types"),
        ("application/a.py", "import google.genai.types as t"),
        (
            "interface/cli/a.py",
            "import os\nx = os.environ.get('A')\nfrom dotenv import load_dotenv",
        ),
        ("infrastructure/config/s.py", "import os\nx = os.getenv('A')"),
        (
            "harness/context/assembly.py",
            "SystemMessage(content='x')\nLlmAgent(instruction='x')",
        ),
        ("application/a.py", "import os.path\np = os.path.join('a', 'b')"),
        (
            "application/a.py",
            "d = {'role': 'user', 'content': 'x'}\nLlmAgent(name='a', tools=[])",
        ),
    ],
)
def test_checker_allows(rel, source):
    assert violations(rel, source) == []
