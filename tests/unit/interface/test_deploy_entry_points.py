"""F1 (Stage 7 review, D-117): every process the deployment starts exists.

The combined worker (the ``worker`` target that ``docker-compose.yml`` runs)
started ``python -m workers.run_all``, which launched ``workers.queue_worker``
and ``earnings_agents.cli.worker``; all three paths were gone since S3.15, so
the container exited at once. These tests check every Dockerfile ``CMD`` and
every child command of the supervisor.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _dockerfile_cmds() -> list[list[str]]:
    return [
        json.loads(m.group(1))
        for m in re.finditer(r"^CMD (\[.*\])$", (ROOT / "Dockerfile").read_text(), re.M)
    ]


def _console_scripts() -> dict[str, str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    return data["project"]["scripts"]


def _assert_runnable_module(name: str) -> None:
    spec = importlib.util.find_spec(name)
    assert spec is not None and spec.origin, f"no module {name}"
    assert 'if __name__ == "__main__":' in Path(spec.origin).read_text(), name


def _assert_console_script(name: str) -> None:
    target = _console_scripts()[name]
    module, func = target.split(":")
    assert callable(getattr(importlib.import_module(module), func)), target


def _assert_command(cmd: list[str]) -> None:
    if "-m" in cmd:
        _assert_runnable_module(cmd[cmd.index("-m") + 1])
    else:
        _assert_console_script(Path(cmd[0]).name)


def test_the_dockerfile_has_the_three_service_commands():
    assert len(_dockerfile_cmds()) == 3


@pytest.mark.parametrize("cmd", _dockerfile_cmds(), ids=lambda c: " ".join(c))
def test_every_dockerfile_cmd_runs_existing_code(cmd):
    _assert_command(cmd)


def test_the_supervisor_starts_existing_workers(monkeypatch):
    from gotham.interface.workers import run_all

    started: list[list[str]] = []

    class ExitedProc:
        def __init__(self, cmd):
            started.append(cmd)

        def poll(self):
            return 0

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(run_all.subprocess, "Popen", ExitedProc)
    monkeypatch.setattr(run_all.signal, "signal", lambda *a: None)
    monkeypatch.delenv("CLEAR_QUEUES_ON_START", raising=False)
    monkeypatch.setenv("REDIS_QUEUE_10KQ", "q:10kq")
    monkeypatch.setenv("REDIS_QUEUE_8K", "q:8k")
    assert run_all.main() == 1  # a worker exiting stops the supervisor

    assert len(started) == 2
    for cmd in started:
        _assert_command(cmd)
    assert started[0][-2:] == ["--queue-name", "q:10kq"]
    assert started[1][-2:] == ["--queue-name", "q:8k"]


def test_compose_takes_the_llm_settings_from_env_only():
    """D-226, D-227: no provider, model or address is built into compose. The
    container needs its own Ollama address: localhost is the container itself."""
    compose = (ROOT / "docker-compose.yml").read_text()
    llm_lines = re.findall(r"^\s+(\w*(?:LLM|MODEL|OLLAMA)\w*):\s+(\S+)$", compose, re.M)
    assert llm_lines == [("OLLAMA_BASE_URL", "${OLLAMA_BASE_URL_DOCKER:-}")]
    assert '"host.docker.internal:host-gateway"' in compose
