"""Dry-run readiness checks of the earnings CLI (F3c, D-124).

``_check_llm`` reports whether the selected provider is configured;
``_check_ollama`` whether the local model is pulled. No network: the key
constants and ``requests.get`` are patched.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gotham.interface.cli import earnings as cli


@pytest.mark.parametrize(
    ("provider", "key_name", "label"),
    [
        ("groq", "GROQ_API_KEY", "Groq"),
        ("gemini", "GEMINI_API_KEY", "Gemini"),
        ("deepseek", "DEEPSEEK_API_KEY", "DeepSeek"),
    ],
)
def test_check_llm_reports_a_missing_or_present_key(
    monkeypatch, provider, key_name, label
):
    monkeypatch.setattr(cli, "LLM_PROVIDER", provider)
    monkeypatch.setattr(cli, key_name, "")
    ok, detail = cli._check_llm()
    assert not ok and detail.startswith(f"{label} API key missing")
    monkeypatch.setattr(cli, key_name, "test-key")
    ok, detail = cli._check_llm()
    assert ok and detail.startswith(f"{label} configured")


def _tags(status, models):
    return lambda url, timeout: SimpleNamespace(
        status_code=status, json=lambda: {"models": [{"name": m} for m in models]}
    )


def test_check_ollama(monkeypatch):
    monkeypatch.setattr(cli, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(cli, "OLLAMA_MODEL", "qwen3:8b")
    monkeypatch.setattr(cli, "OLLAMA_BASE_URL", "")
    ok, detail = cli._check_llm()
    assert not ok and "set OLLAMA_BASE_URL in .env" in detail
    monkeypatch.setattr(cli, "OLLAMA_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(cli.requests, "get", _tags(200, ["qwen3:8b"]))
    assert cli._check_llm() == (True, "Ollama OK — model 'qwen3:8b' available")
    monkeypatch.setattr(cli.requests, "get", _tags(200, []))
    assert cli._check_ollama() == (
        False,
        "Model 'qwen3:8b' not pulled (available: none)",
    )
    monkeypatch.setattr(cli.requests, "get", _tags(503, []))
    assert cli._check_ollama() == (False, "Ollama responded 503")

    def down(url, timeout):
        raise OSError("refused")

    monkeypatch.setattr(cli.requests, "get", down)
    assert cli._check_ollama() == (False, "Ollama unreachable: refused")
