"""Layer rules, checked on the source (D-143).

import-linter enforces the layers, but it does not see one form: a
``from gotham.infrastructure.config import earnings`` inside a function in
application code got through before D-140. This test reads every module
under ``domain/``, ``harness/`` and ``application/`` and checks each import
statement, in any scope, against the layers below it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "gotham"

#: what each layer must not import (module prefixes)
FORBIDDEN = {
    "domain": (
        "gotham.harness",
        "gotham.application",
        "gotham.infrastructure",
        "gotham.interface",
    ),
    "harness": ("gotham.application", "gotham.infrastructure", "gotham.interface"),
    "application": ("gotham.infrastructure", "gotham.interface"),
}
#: I/O libraries only infrastructure may import (as in .importlinter)
IO_LIBRARIES = (
    "pymongo",
    "redis",
    "requests",
    "httpx",
    "urllib3",
    "aiohttp",
    "playwright",
    "arelle",
    "dotenv",
    "diskcache",
    "litellm",
    "openai",
    "ollama",
)


def _imported(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        # ``from pkg import mod`` may import the submodule ``pkg.mod``
        return [node.module] + [f"{node.module}.{a.name}" for a in node.names]
    return []


def _violations(layer: str) -> list[str]:
    banned = FORBIDDEN[layer] + IO_LIBRARIES
    out = []
    for path in sorted((SRC / layer).rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            for name in _imported(node):
                if any(name == b or name.startswith(b + ".") for b in banned):
                    rel = path.relative_to(SRC.parent)
                    out.append(f"{rel}:{node.lineno} imports {name}")
    return sorted(set(out))


@pytest.mark.parametrize("layer", sorted(FORBIDDEN))
def test_layer_imports_only_the_layers_below(layer):
    assert _violations(layer) == []


def test_the_check_sees_function_level_from_imports(tmp_path):
    tree = ast.parse(
        "def f():\n    from gotham.infrastructure.config import earnings as c\n"
    )
    names = [n for node in ast.walk(tree) for n in _imported(node)]
    assert "gotham.infrastructure.config.earnings" in names
