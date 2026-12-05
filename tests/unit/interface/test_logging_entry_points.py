"""Root-logger handlers each entry point installs (C2 logging bootstrap).

Entry points that configure logging at import time are imported in a fresh
interpreter; the snapshot records level, handler type and formatter. These
pin the setup from before the entry points moved to
``observability.logging.configure_basic``.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys

import pytest

_SNAPSHOT = """
import importlib, json, logging, sys
for name in sys.argv[1:]:
    importlib.import_module(name)
root = logging.getLogger()
print(json.dumps({
    "level": logging.getLevelName(root.level),
    "handlers": [
        {
            "type": type(h).__name__,
            "level": logging.getLevelName(h.level),
            "fmt": h.formatter._fmt if h.formatter else None,
            "datefmt": h.formatter.datefmt if h.formatter else None,
            "stream": getattr(getattr(h, "stream", None), "name", None),
        }
        for h in root.handlers
    ],
}))
"""


def _snapshot(*modules: str) -> dict:
    out = subprocess.run(
        [sys.executable, "-c", _SNAPSHOT, *modules],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


_STDERR = {"level": "NOTSET", "datefmt": None, "stream": "<stderr>"}


@pytest.mark.parametrize(
    ("modules", "expected"),
    [
        (
            ("gotham.interface.cli.earnings",),
            {
                "level": "WARNING",
                "handlers": [
                    {
                        "type": "StreamHandler",
                        "fmt": "%(asctime)s %(levelname)s %(name)s: %(message)s",
                        **_STDERR,
                    }
                ],
            },
        ),
        (
            # the worker imports the CLI module first, then forces INFO
            ("gotham.interface.workers.earnings_worker",),
            {
                "level": "INFO",
                "handlers": [
                    {
                        "type": "StreamHandler",
                        "fmt": "%(asctime)s %(levelname)s %(name)s: %(message)s",
                        **_STDERR,
                    }
                ],
            },
        ),
    ],
)
def test_import_time_logging_setup(modules, expected):
    assert _snapshot(*modules) == expected


def test_configure_basic_matches_basic_config():
    probe = """
import json, logging, sys
from gotham.infrastructure.observability.logging import configure_basic
configure_basic(level=logging.WARNING, format="A %(message)s")
configure_basic(level=logging.DEBUG, format="B %(message)s")  # no-op, like basicConfig
first = [(h.formatter._fmt, logging.getLogger().level) for h in logging.getLogger().handlers]
configure_basic(level=logging.INFO, format="C %(message)s", force=True)
second = [(h.formatter._fmt, logging.getLogger().level) for h in logging.getLogger().handlers]
print(json.dumps([first, second]))
"""
    out = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [
        [["A %(message)s", 30]],
        [["C %(message)s", 20]],
    ]


@pytest.fixture
def bare_root_logger():
    root = logging.getLogger()
    saved = (root.level, root.handlers[:])
    root.handlers.clear()
    yield root
    root.handlers[:] = saved[1]
    root.setLevel(saved[0])


@pytest.mark.parametrize(("argv", "level"), [([], "WARNING"), (["-v"], "DEBUG")])
def test_filings_cli_main_logging_setup(bare_root_logger, monkeypatch, argv, level):
    from gotham.interface.cli import filings_cli

    monkeypatch.setattr(filings_cli, "_wire_progress_callbacks", lambda **kw: None)

    def missing(*a, **kw):
        raise FileNotFoundError("batch.json")

    monkeypatch.setattr(filings_cli, "run_batch_mode", missing)
    bare_root_logger.handlers.clear()  # pytest adds its capture handler per test
    assert filings_cli.main(["--batch", "batch.json", *argv]) == 2
    root = bare_root_logger
    assert logging.getLevelName(root.level) == level
    assert [(type(h).__name__, h.formatter._fmt) for h in root.handlers] == [
        ("StreamHandler", "%(levelname)s %(name)s: %(message)s")
    ]
