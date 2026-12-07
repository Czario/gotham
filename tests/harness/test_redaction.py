"""SEC-5 (D-100): secrets never reach logs, progress messages or job errors.

`gotham.harness.tracing.redaction` masks registered secret values and the
usual key/token shapes; the logging bootstrap installs it for every record
(message and traceback); both agent loops redact a provider error before it
is logged, published or raised.
"""

from __future__ import annotations

import io
import logging

import pytest

from gotham.harness.tracing import redaction
from gotham.harness.tracing.redaction import MASK, redact, register_secret


def fake(prefix: str, body: str) -> str:
    """A fake key, built at runtime so secret scanners see no key literal."""
    return prefix + body


SK = fake("sk-", "abcdef1234567890XYZ")
SK_MASKED = fake("sk-", "proj-****wxyz")
GSK = fake("gsk_", "ABCDEFGH12345678")
AIZA = fake("AIza", "SyA-1234567890abcdefghij")
JSON_KEY = fake("abc123", "def456ghi")
LIVE = fake("sk-", "live0123456789abcdef")


@pytest.fixture(autouse=True)
def _clean_registry():
    saved = set(redaction._SECRETS)
    redaction._SECRETS.clear()
    yield
    redaction._SECRETS.clear()
    redaction._SECRETS.update(saved)


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        (f"Incorrect API key provided: {SK}.", SK),
        (f"Incorrect API key provided: {SK_MASKED}", SK_MASKED),
        (f"groq said: invalid key {GSK}", GSK),
        (f"GET https://x.googleapis.com/v1/m?key={AIZA}&alt=sse", AIZA),
        ("url /v1?api_key=s3cr3tvalue123&x=1", "s3cr3tvalue123"),
        (
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
            "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        ),
        (f'{{"api_key": "{JSON_KEY}"}}', JSON_KEY),
        ("headers={'x-api-key': 'k-998877665544'}", "k-998877665544"),
    ],
)
def test_key_shapes_are_masked(text, leak):
    out = redact(text)
    assert leak not in out
    assert MASK in out


@pytest.mark.parametrize(
    "text",
    [
        "Error code: 402 - {'error': {'message': 'Insufficient Balance'}}",
        "HTTP 503 upstream connect error",
        "Revenue for the task-force segment was $12.4 million",
        "Item 7. Management's Discussion and Analysis",
        "",
    ],
)
def test_ordinary_text_is_unchanged(text):
    assert redact(text) == text


def test_registered_secret_values_are_masked_anywhere():
    register_secret("plain-looking-secret-value")
    out = redact("connect failed for user plain-looking-secret-value at host")
    assert "plain-looking-secret-value" not in out
    assert out == f"connect failed for user {MASK} at host"


@pytest.mark.parametrize("value", ["", "   ", "short"])
def test_empty_or_short_values_are_not_registered(value):
    register_secret(value)
    assert not redaction._SECRETS


def test_redact_accepts_non_strings():
    assert redact(None) == "None"
    assert redact(402) == "402"


# ── every log record, traceback included ─────────────────────────────────────


def _capture(logger_name: str) -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger = logging.getLogger(logger_name)
    logger.handlers[:] = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


@pytest.fixture
def installed():
    original = logging.getLogRecordFactory()
    redaction.install_log_redaction()
    yield
    logging.setLogRecordFactory(original)


def test_log_messages_and_tracebacks_are_redacted(installed):
    register_secret("registered-secret-123")
    logger, stream = _capture("test.redaction.records")
    try:
        raise RuntimeError(f"401 Incorrect API key provided: {LIVE}")
    except RuntimeError:
        logger.error("call failed for %s", "registered-secret-123", exc_info=True)
    out = stream.getvalue()
    assert "registered-secret-123" not in out
    assert LIVE not in out
    assert "Traceback" in out and "Incorrect API key provided" in out


def test_install_is_idempotent(installed):
    factory = logging.getLogRecordFactory()
    redaction.install_log_redaction()
    assert logging.getLogRecordFactory() is factory


def test_a_bad_format_call_does_not_raise_from_the_factory(installed, monkeypatch):
    # Without redaction logging reports a bad format at emit time and never
    # raises; the redacting factory must keep that (it formats eagerly).
    monkeypatch.setattr(logging, "raiseExceptions", False)
    logger, _ = _capture("test.redaction.badformat")
    logger.error("needs two %s %s", "only-one")


def test_logging_bootstraps_install_redaction(monkeypatch):
    from gotham.infrastructure.observability import logging as obs_logging

    original = logging.getLogRecordFactory()
    try:
        obs_logging.configure_basic(level=logging.INFO, force=True)
        assert getattr(logging.getLogRecordFactory(), "_gotham_redacting", False)
    finally:
        logging.setLogRecordFactory(original)


# ── Settings registers its secrets ───────────────────────────────────────────


def test_settings_from_env_registers_api_keys(monkeypatch):
    from gotham.infrastructure.config.settings import Settings

    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key-value-0001")
    monkeypatch.setenv("GROQ_API_KEY", "groq-key-value-0002")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key-value-0003")
    Settings.from_env()
    out = redact("ds-key-value-0001 groq-key-value-0002 gem-key-value-0003")
    assert out == f"{MASK} {MASK} {MASK}"


# ── both agent loops ─────────────────────────────────────────────────────────


def test_provider_error_is_redacted_everywhere_it_goes(monkeypatch):
    from tests.support.fake_llm import ScriptedChatModel
    from gotham.domain.errors import AgentProviderError
    from gotham.harness.loop import earnings_loop as ea
    from gotham.harness.loop import filings_loop as fa
    from gotham.harness.tracing import hooks

    leak = fake("sk-", "leak0123456789abcdefg")
    events: list[dict] = []
    calls: list[str] = []
    hooks.set_call_callback(calls.append)
    try:
        for name in ("filings", "earnings"):
            llm = ScriptedChatModel(
                [RuntimeError(f"401 Incorrect API key provided: {leak}")]
            )
            with pytest.raises(AgentProviderError) as info:
                if name == "filings":
                    fa.run_agent_loop(
                        "SYSTEM", "START", [], chat_llm=llm, on_event=events.append
                    )
                else:
                    monkeypatch.setattr(ea, "build_chat_llm", lambda llm=llm: llm)
                    ea.run_agent_loop("SYSTEM", "START", [])
            assert leak not in str(info.value), name
            assert "Incorrect API key provided" in str(info.value), name
    finally:
        hooks.set_call_callback(None)
    assert calls and not [c for c in calls if leak in c]
    assert [e for e in events if e.get("event") == "provider_error"]
    assert not [e for e in events if leak in str(e)]
