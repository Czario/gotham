"""Quiet Arelle's logging (C11f, DUP-18): one filter, one silencing routine.

Used by the XBRL parser and the SEC URL detector, which had identical copies
(D-66). Importing this module does not import Arelle.
"""

from __future__ import annotations

import logging

ARELLE_LOGGER_NAMES = (
    "arelle",
    "arelle.ModelXbrl",
    "arelle.ModelDocument",
    "arelle.ValidateInlineXBRL",
)


# Custom filter to suppress Arelle transformation namespace warnings
class ArelleTransformationWarningFilter(logging.Filter):
    """Filter out noisy Arelle warnings that don't affect extraction"""

    def filter(self, record):
        message = record.getMessage()

        # Suppress invalidTransformation warnings - they're harmless and clutter output
        if "invalidTransformation" in message:
            return False
        # Suppress messages about unrecognized transformation namespace
        if "unrecognized transformation namespace" in message:
            return False
        # Suppress resourceIdDuplication warnings - duplicate IDs in inline XBRL (common, harmless)
        if "resourceIdDuplication" in message:
            return False
        # Suppress xmlSchema:syntax warnings - malformed HTML in old filings (doesn't prevent extraction)
        if "xmlSchema:syntax" in message:
            return False
        # Suppress "Opening and ending tag mismatch" - old filing HTML issues
        if "Opening and ending tag mismatch" in message:
            return False

        return True


def silence_arelle_loggers() -> None:
    """Add the filter to Arelle's loggers, show only CRITICAL, drop their
    handlers and stop propagation. Each call adds another filter instance,
    as both callers always did."""
    for logger_name in ARELLE_LOGGER_NAMES:
        arelle_logger = logging.getLogger(logger_name)
        arelle_logger.addFilter(ArelleTransformationWarningFilter())
        arelle_logger.setLevel(logging.CRITICAL)
        arelle_logger.handlers = []
        arelle_logger.propagate = False


__all__ = [
    "ARELLE_LOGGER_NAMES",
    "ArelleTransformationWarningFilter",
    "silence_arelle_loggers",
]
