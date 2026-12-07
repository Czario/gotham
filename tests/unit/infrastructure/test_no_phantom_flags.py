"""FA-5 / KB-20 (D-109): no configuration flag that does nothing.

Each of these was defined, exported or documented, but nothing read it, so
operators believed they had a control they did not have. Each is deleted
(the real controls: ``--no-resume`` for the batch, ``AGENT_STATE_DIR`` /
``AGENT_SESSION_FILE`` for the ledgers, the fixed recovery bound).
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

PHANTOMS = [
    "HIERARCHY_AGENT_ENABLED",
    "HIERARCHY_AGENT_FAILURE_POLICY",
    "CONCEPT_AGENT_ENABLED",
    "CONCEPT_AGENT_FAILURE_POLICY",
    "AGENT_MODE",
    "AGENT_REVIEW_ENABLED",
    "NODE_MAX_RETRIES",
    "AGENT_SESSION_ENABLED",
    "AGENT_BATCH_RESUME",
    "AGENT_AUDIT_DIR",
]


@pytest.mark.parametrize("name", PHANTOMS)
def test_flag_is_gone_from_settings_config_and_env_example(name):
    from gotham.infrastructure.config import filings
    from gotham.infrastructure.config.settings import Settings

    assert name.lower() not in Settings.model_fields
    assert not hasattr(filings, name)
    assert name not in filings.__all__
    env_names = {
        line.split("=", 1)[0].strip()
        for line in (ROOT / "env.example").read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert name not in env_names


@pytest.mark.parametrize("name", PHANTOMS)
def test_no_source_file_mentions_the_flag(name):
    hits = [
        str(p.relative_to(ROOT))
        for p in (ROOT / "src" / "gotham").rglob("*.py")
        if name in p.read_text(errors="ignore")
    ]
    assert hits == []


def test_memory_flag_lives_only_where_it_is_read():
    from gotham.infrastructure.config import earnings, filings

    assert hasattr(earnings, "MEMORY_ENABLED")  # read by the earnings agent
    assert not hasattr(filings, "MEMORY_ENABLED")  # filings has no memory
    assert "MEMORY_ENABLED" not in filings.__all__
