"""Mask secrets in text that leaves the process (SEC-5, D-100).

Provider SDK errors can echo API keys (``Incorrect API key provided: sk-…``),
``?key=`` URLs and auth headers. Text bound for logs, progress messages
(Redis), run records or job errors goes through :func:`redact` first.

Two kinds of secret are masked:

- values registered at startup with :func:`register_secret` (the settings
  loader registers every API key it reads);
- the usual key and token shapes, so a key that was never registered (a
  provider echoing someone else's, or a key read outside Settings) is masked
  too.

:func:`install_log_redaction` applies it to every log record, message and
traceback, through the record factory, so it covers all loggers and
handlers; the logging bootstrap in ``infrastructure/observability`` calls it.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

MASK = "[REDACTED]"
#: Shorter values are not registered: they would mask ordinary words.
MIN_SECRET_CHARS = 8

_SECRETS: set[str] = set()
_LOCK = threading.Lock()

# (pattern, replacement); a kept prefix is group 1.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # provider key shapes: OpenAI/DeepSeek/Anthropic (sk-…, incl. masked
    # sk-proj-****abcd), Groq (gsk_…), Google (AIza…)
    (re.compile(r"\bsk-[A-Za-z0-9_\-*]{6,}"), MASK),
    (re.compile(r"\bgsk_[A-Za-z0-9]{8,}"), MASK),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"), MASK),
    # Authorization headers: keep the header name and scheme
    (
        re.compile(
            r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?(?:bearer|basic)?\s*)[^\s'\",}]+"
        ),
        r"\1" + MASK,
    ),
    # key-ish query parameters
    (
        re.compile(r"(?i)([?&](?:key|api_key|apikey|access_token|token)=)[^&\s'\"]+"),
        r"\1" + MASK,
    ),
    # key-ish fields in JSON, dict reprs and headers
    (
        re.compile(
            r"(?i)(['\"]?(?:api[_-]?key|x-api-key|x-goog-api-key|access[_-]?token)"
            r"['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+"
        ),
        r"\1" + MASK,
    ),
]


def register_secret(value: Any) -> None:
    """Mask *value* wherever it appears from now on (no-op when too short)."""
    text = str(value or "").strip()
    if len(text) < MIN_SECRET_CHARS:
        return
    with _LOCK:
        _SECRETS.add(text)


def redact(text: Any) -> str:
    """Return *text* with registered secrets and key/token shapes masked."""
    out = str(text)
    if not out:
        return out
    for secret in sorted(_SECRETS, key=len, reverse=True):
        if secret in out:
            out = out.replace(secret, MASK)
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def install_log_redaction() -> None:
    """Redact every log record from now on (idempotent).

    The record factory renders the message eagerly and masks it; a record
    with ``exc_info`` gets a masked ``exc_text``, which formatters use instead
    of formatting the traceback again. A record whose format arguments do not
    fit is left untouched, so logging reports it at emit time as before.
    """
    current = logging.getLogRecordFactory()
    if getattr(current, "_gotham_redacting", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = current(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - logging reports it at emit time
            return record
        record.msg, record.args = redact(message), ()
        if record.exc_info and not record.exc_text:
            record.exc_text = redact(
                logging.Formatter().formatException(record.exc_info)
            )
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return record

    factory._gotham_redacting = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
