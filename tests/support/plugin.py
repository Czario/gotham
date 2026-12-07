"""Hermetic-test pytest plugin, loaded for every run via ``-p tests.support.plugin``.

It runs before any project module is imported, so it can:

1. **Isolate the environment.** ``.env`` is never loaded (``load_dotenv`` is a
   no-op) and every project environment variable is reset to a fixed test
   value.  The developer's keys, Mongo URI and provider choice cannot leak in.
   Set ``GOTHAM_TEST_USE_DOTENV=1`` to opt out (only for live runs).
2. **Block the network.** Non-loopback sockets raise ``NetworkBlocked``.
3. **Block real LLM providers.** SDK calls raise ``RealProviderCallBlocked``.
4. Register markers, the ``--update-golden`` option and directory auto-markers.

Tests opt out of 2 and 3 with ``@pytest.mark.requires_network`` or
``@pytest.mark.live``.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

import pytest

from tests.support import golden, guards

# ── 1. environment isolation (import time, before project imports) ───────────

_PROJECT_ENV = re.compile(
    r"^(AGENT_|DEEPSEEK_|GROQ_|GEMINI_|OLLAMA_|OPENAI_|ANTHROPIC_|GOOGLE_API|MONGODB_|"
    r"DATABASE_NAME|NORMALIZE_DB_NAME|SOURCE_DB_NAME|REDIS_|SEC_|LLM_|MODEL_NAME|"
    r"HIERARCHY_|GUIDANCE_|EARNINGS_|RUN_LOGS_|IR_TEMP_|RESTATEMENT_|EDGAR_|FETCH_|"
    r"EXTRACTION_|INDEX_LLM_|MEMORY_ENABLED|STRICT_ACCURACY|NODE_MAX_RETRIES|"
    r"PROMPT_HISTORY|Q4_ALLOW|SIXK_|CLEAR_QUEUES|DEBUG_HTML|CONCEPT_|SOURCE_GROUNDING|"
    r"ASML_|TSM_)"
)

TEST_TMP = Path(tempfile.mkdtemp(prefix="gotham-tests-"))

# Fixed values every test sees unless it overrides them with monkeypatch.
# Loopback port 9 (discard) makes any accidental real DB connection fail fast.
TEST_ENV = {
    "MONGODB_URI": "mongodb://127.0.0.1:9/?serverSelectionTimeoutMS=300&connectTimeoutMS=300",
    "DATABASE_NAME": "normalize_data",
    "REDIS_URL": "redis://127.0.0.1:9/0",
    "LLM_PROVIDER": "deepseek",
    "MODEL_NAME": "fake-model",
    "DEEPSEEK_API_KEY": "test-key-not-real",
    "LLM_CACHE": "0",
    "SEC_USER_AGENT": "gotham-tests test@example.invalid",
    "SEC_HTML_DOWNLOAD_PATH": str(TEST_TMP / "sec_html_filings"),
    "RUN_LOGS_DIR": str(TEST_TMP / "logs"),
    "AGENT_STATE_DIR": str(TEST_TMP / "agent_state"),
    "IR_TEMP_FILINGS_DIR": str(TEST_TMP / "ir-filings"),
    # Pre-existing suite expectations (kept from tests/conftest.py).
    "HIERARCHY_AGENT_ENABLED": "0",
    "GUIDANCE_ENABLED": "1",
    "GUIDANCE_LLM_ENABLED": "1",
}


def _isolate_environment() -> None:
    if os.getenv("GOTHAM_TEST_USE_DOTENV") == "1":
        return
    for key in list(os.environ):
        if _PROJECT_ENV.match(key):
            del os.environ[key]
    os.environ.update(TEST_ENV)

    import dotenv
    import dotenv.main

    def _no_dotenv(*_a, **_k):
        return False

    dotenv.load_dotenv = _no_dotenv
    dotenv.main.load_dotenv = _no_dotenv


_isolate_environment()


def _fail_fast_on_dead_test_mongo() -> None:
    """Production code passes its own serverSelectionTimeoutMS (often 5000),
    overriding the fast timeout in the test URI, so every unit test that
    touches the (deliberately unreachable) test Mongo waited ~5 s.  Clients
    aimed at the dead test address now give up after 1 ms.  Real databases
    (integration tests, TEST_MONGODB_URI) are untouched."""
    import pymongo.mongo_client

    original = pymongo.mongo_client.MongoClient.__init__
    if getattr(original, "_gotham_fast_fail", False):
        return
    dead = ("127.0.0.1:9", "localhost:9")

    def __init__(self, host=None, port=None, *args, **kwargs):
        target = os.environ.get("MONGODB_URI", "") if host is None else str(host)
        if any(d in target for d in dead) or port == 9:
            kwargs["serverSelectionTimeoutMS"] = 1
            kwargs["connectTimeoutMS"] = 1
        original(self, host, port, *args, **kwargs)

    __init__._gotham_fast_fail = True
    pymongo.mongo_client.MongoClient.__init__ = __init__


if os.getenv("GOTHAM_TEST_USE_DOTENV") != "1":
    _fail_fast_on_dead_test_mongo()

# ── 2. network guard ─────────────────────────────────────────────────────────
guards.install_network_guard()


# ── 4. options, markers, auto-markers ────────────────────────────────────────

MARKERS = {
    "unit": "fast isolated test (auto-applied under tests/unit and normalization/tests)",
    "characterization": "pins CURRENT behavior, right or wrong (auto-applied under tests/characterization)",
    "harness": "agent harness: loop, tools, context (auto-applied under tests/harness)",
    "architecture": "layer rules of src/gotham (auto-applied under tests/architecture)",
    "integration": "talks to a fake or containerized service (auto-applied under tests/integration)",
    "e2e": "end-to-end smoke flow (auto-applied under tests/e2e)",
    "eval": "agent-behavior eval; excluded from the default run (auto-applied under tests/evals)",
    "slow": "takes more than a few seconds",
    "requires_network": "needs real network access; opts out of the network guard",
    "requires_database": "needs a real MongoDB (TEST_MONGODB_URI or Docker)",
    "requires_docker": "needs a running Docker daemon (testcontainers)",
    "requires_browser": "needs Playwright Chromium installed",
    "live": "calls real LLM providers / SEC; never run by default",
    "local_provider": "real LLM SDKs against a fake server on loopback; keeps the network guard",
    "quarantine": "known failing or flaky; tracked in docs/refactor/known-bugs.md",
}

_DIR_MARKERS = [
    ("/tests/characterization/", "characterization"),
    ("/tests/harness/", "harness"),
    ("/tests/architecture/", "architecture"),
    ("/tests/integration/", "integration"),
    ("/tests/e2e/", "e2e"),
    ("/tests/evals/", "eval"),
    ("/tests/unit/", "unit"),
    ("/normalization/tests/", "unit"),
]


def pytest_addoption(parser):
    parser.addoption(
        "--update-golden",
        action="store_true",
        default=False,
        help="rewrite tests/golden snapshot files instead of comparing",
    )


def pytest_configure(config):
    for name, desc in MARKERS.items():
        config.addinivalue_line("markers", f"{name}: {desc}")
    golden.UPDATE = bool(config.getoption("--update-golden"))


QUARANTINE_FILE = Path(__file__).resolve().parent.parent / "quarantine.txt"


def _load_quarantine() -> list[tuple[str, str, str]]:
    entries = []
    if not QUARANTINE_FILE.exists():
        return entries
    for raw in QUARANTINE_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        prefix, bug_id, reason = (part.strip() for part in line.split("|", 2))
        entries.append((prefix, bug_id, reason))
    return entries


def pytest_collection_modifyitems(config, items):
    quarantine = _load_quarantine()
    rootdir = Path(str(config.rootpath))
    for item in items:
        path = "/" + str(item.path).replace(os.sep, "/").lstrip("/")
        for fragment, marker in _DIR_MARKERS:
            if fragment in path:
                item.add_marker(getattr(pytest.mark, marker))
                break
        try:
            rel = Path(str(item.path)).resolve().relative_to(rootdir).as_posix()
        except ValueError:
            rel = item.nodeid
        nodeid = (
            rel + item.nodeid[item.nodeid.find("::") :] if "::" in item.nodeid else rel
        )
        for prefix, bug_id, reason in quarantine:
            if (
                nodeid == prefix
                or nodeid.startswith(prefix + "::")
                or nodeid.startswith(prefix + "[")
            ):
                item.add_marker(pytest.mark.quarantine)
                item.add_marker(
                    pytest.mark.xfail(
                        strict=True, reason=f"quarantined {bug_id}: {reason}"
                    )
                )
                break


# ── 2 + 3. per-test guards ───────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _hermetic_guards(request, monkeypatch):
    opted_out = any(
        request.node.get_closest_marker(m) for m in ("requires_network", "live")
    )
    guards.set_network_allowed(opted_out)
    # local_provider: real SDKs against a fake on loopback; the network guard
    # stays on, so nothing past 127.0.0.1 is reachable.
    if not opted_out and not request.node.get_closest_marker("local_provider"):
        for cls, attr in guards.provider_patches():
            monkeypatch.setattr(cls, attr, guards.blocker())
    yield
    guards.set_network_allowed(False)


@pytest.fixture
def scripted_llm(monkeypatch):
    """Factory: ``scripted_llm([...], pipeline="earnings")`` installs a ScriptedChatModel."""
    from tests.support.fake_llm import ScriptedChatModel, install_chat_llm

    def _make(script, pipeline: str = "both", repeat_last: bool = False):
        return install_chat_llm(
            monkeypatch,
            ScriptedChatModel(list(script), repeat_last=repeat_last),
            pipeline,
        )

    return _make


@pytest.fixture
def mongo():
    """In-memory MongoDB client (mongomock)."""
    from tests.support.fakes import mongo_client

    return mongo_client()


@pytest.fixture
def fake_redis():
    """In-memory Redis (fakeredis)."""
    from tests.support.fakes import redis_client

    return redis_client()


@pytest.fixture
def fake_http(monkeypatch):
    """Route ``requests`` calls to canned responses (see tests.support.fakes.FakeHttp)."""
    from tests.support.fakes import FakeHttp

    return FakeHttp().install(monkeypatch)


@pytest.fixture(autouse=True)
def _restore_company_lock():
    """Each test starts and ends with the process's company lock unchanged.

    Worker startup installs a Redis lease process-wide (CONC-1a); a test that
    runs a worker's main must not leave it for the tests after it.
    """
    from gotham.application import company_lock

    saved = company_lock.get_company_lock()
    yield
    company_lock.configure_company_lock(saved)
