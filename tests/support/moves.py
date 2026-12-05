"""What Stage 3 moved where, read from the repo itself (deleted in S3.17).

Two kinds of move keep an old import path working:

- whole modules: a two-line alias stub at the old path
  (``alias_module(__name__, "gotham....")``), found by scanning the tree;
- names cut out of a module that stays (``PARTIAL_MOVES``): the old module
  re-exports them, so they are the same objects.

The public-API golden uses this to keep describing moved code under its old
names, so a move shows no golden diff; only a real API change does.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEGACY_EXCLUDE = {
    "src",
    "tests",
    ".venv",
    ".git",
    "tools",
    "docs",
    "node_modules",
    "build",
    "dist",
}

# new module -> the module it was cut from (which re-exports its names)
PARTIAL_MOVES: dict[str, str] = {
    "gotham.domain.earnings.period": "earnings_agents.agent.period",
    "gotham.domain.statements.statement_type": (
        "core.extractors.sec_presentation_extractor"
    ),
}


def stub_files() -> list[Path]:
    out = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in LEGACY_EXCLUDE or "normalization/tests" in rel.as_posix():
            continue
        if "alias_module(" in path.read_text(encoding="utf-8", errors="ignore"):
            out.append(path)
    return sorted(out)


def stub_target(path: Path) -> str | None:
    """Return the alias target if the file is exactly a stub, else None."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = [
        n
        for n in tree.body
        if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
    ]
    if len(body) != 2:
        return None
    imp, call = body
    if not (
        isinstance(imp, ast.ImportFrom)
        and imp.module == "gotham._compat"
        and [a.name for a in imp.names] == ["alias_module"]
    ):
        return None
    if not (
        isinstance(call, ast.Expr)
        and isinstance(call.value, ast.Call)
        and getattr(call.value.func, "id", None) == "alias_module"
        and len(call.value.args) == 2
        and isinstance(call.value.args[0], ast.Name)
        and call.value.args[0].id == "__name__"
        and isinstance(call.value.args[1], ast.Constant)
    ):
        return None
    return call.value.args[1].value


def old_module_name(path: Path) -> str:
    """The import name of a legacy file (normalization is installed flat)."""
    rel = path.relative_to(ROOT).with_suffix("")
    parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
    return ".".join(parts).removeprefix("normalization.src.")


@cache
def old_names() -> dict[str, str]:
    """new module name -> old module name, for every move so far."""
    out = dict(PARTIAL_MOVES)
    for path in stub_files():
        target = stub_target(path)
        if target is not None:
            out[target] = old_module_name(path)
    return out
