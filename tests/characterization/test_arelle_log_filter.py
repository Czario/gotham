"""Characterization: the Arelle log filter (C11f, DUP-18). Both copies (URL
detector, XBRL parser) drop the same messages; recorded before they became
``infrastructure/xbrl/arelle_logging.py`` (D-66)."""

from __future__ import annotations

import logging

import pytest

MESSAGES = {
    "ix11.10.1.2:invalidTransformation in fact": False,
    "unrecognized transformation namespace http://x": False,
    "resourceIdDuplication: id f-1": False,
    "xmlSchema:syntax error at line 3": False,
    "Opening and ending tag mismatch: p and div": False,
    "Fact value for us-gaap:Revenues": True,
    "": True,
}


@pytest.mark.parametrize(
    "module",
    ["gotham.infrastructure.sec.url_detector", "gotham.infrastructure.xbrl.parser"],
)
def test_filter_drops_the_noisy_messages(module):
    import importlib

    cls = importlib.import_module(module).ArelleTransformationWarningFilter
    for msg, kept in MESSAGES.items():
        record = logging.LogRecord("arelle", logging.WARNING, "f", 1, msg, None, None)
        assert cls().filter(record) is kept, msg


def test_silence_arelle_loggers_matches_the_old_loops():
    from gotham.infrastructure.xbrl.arelle_logging import (
        ARELLE_LOGGER_NAMES,
        ArelleTransformationWarningFilter,
        silence_arelle_loggers,
    )

    saved = {}
    for name in ARELLE_LOGGER_NAMES:
        lg = logging.getLogger(name)
        saved[name] = (lg.level, list(lg.handlers), lg.propagate, list(lg.filters))
        lg.addHandler(logging.NullHandler())
    try:
        silence_arelle_loggers()
        for name in ARELLE_LOGGER_NAMES:
            lg = logging.getLogger(name)
            assert lg.level == logging.CRITICAL
            assert lg.handlers == [] and lg.propagate is False
            assert isinstance(lg.filters[-1], ArelleTransformationWarningFilter)
    finally:
        for name, (level, handlers, propagate, filters) in saved.items():
            lg = logging.getLogger(name)
            lg.setLevel(level)
            lg.handlers = handlers
            lg.propagate = propagate
            lg.filters = filters
