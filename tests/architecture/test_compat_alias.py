"""Old import paths stay valid during Stage 3 (gotham._compat.alias_module).

A moved module leaves a two-line stub at its old path:

    from gotham._compat import alias_module
    alias_module(__name__, "gotham.domain.periods.fiscal")

Importing the old name then returns the SAME module object as the new name, so
attribute access, ``from old import x`` and ``monkeypatch.setattr("old.x", ...)``
all reach the moved code. Stubs are removed in step S3.17.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from gotham import _compat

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


@pytest.fixture
def pkg(tmp_path, monkeypatch):
    """A throwaway legacy package ``oldpkg`` and new package ``newpkg``."""
    (tmp_path / "newpkg").mkdir()
    (tmp_path / "newpkg" / "__init__.py").write_text("")
    (tmp_path / "newpkg" / "mod.py").write_text(
        textwrap.dedent(
            """
            VALUE = 1
            def get():
                return VALUE
            class Thing:
                pass
            """
        )
    )
    (tmp_path / "oldpkg").mkdir()
    (tmp_path / "oldpkg" / "__init__.py").write_text("")
    (tmp_path / "oldpkg" / "mod.py").write_text(
        "from gotham._compat import alias_module\n"
        'alias_module(__name__, "newpkg.mod")\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    yield
    for name in ("oldpkg.mod", "oldpkg", "newpkg.mod", "newpkg"):
        sys.modules.pop(name, None)
    _compat.ALIASES.pop("oldpkg.mod", None)


def test_old_and_new_name_are_the_same_module(pkg):
    old = importlib.import_module("oldpkg.mod")
    new = importlib.import_module("newpkg.mod")
    assert old is new
    assert sys.modules["oldpkg.mod"] is sys.modules["newpkg.mod"]


def test_from_import_and_attribute_access_work(pkg):
    from oldpkg import mod  # type: ignore[import-not-found]
    from oldpkg.mod import Thing, get  # type: ignore[import-not-found]

    import newpkg.mod  # type: ignore[import-not-found]

    assert mod is newpkg.mod
    assert get() == 1
    assert Thing is newpkg.mod.Thing


def test_new_name_imported_first_gives_the_same_object(pkg):
    new = importlib.import_module("newpkg.mod")
    assert importlib.import_module("oldpkg.mod") is new


def test_monkeypatching_the_old_path_reaches_the_moved_code(pkg, monkeypatch):
    import newpkg.mod  # type: ignore[import-not-found]

    monkeypatch.setattr("oldpkg.mod.VALUE", 42)
    assert newpkg.mod.get() == 42


def test_alias_is_recorded(pkg):
    importlib.import_module("oldpkg.mod")
    assert _compat.ALIASES["oldpkg.mod"] == "newpkg.mod"


def test_alias_to_a_missing_module_fails_loudly(tmp_path, monkeypatch):
    (tmp_path / "brokenold").mkdir()
    (tmp_path / "brokenold" / "__init__.py").write_text("")
    (tmp_path / "brokenold" / "mod.py").write_text(
        'from gotham._compat import alias_module\nalias_module(__name__, "nowhere.at_all")\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("brokenold.mod")
    for name in ("brokenold.mod", "brokenold"):
        sys.modules.pop(name, None)


def test_gotham_is_importable_without_extra_path_setup():
    """S3.1: the installed project provides `gotham` (src layout), not PYTHONPATH."""
    env = {k: v for k, v in __import__("os").environ.items() if k != "PYTHONPATH"}
    out = subprocess.run(
        [sys.executable, "-c", "import gotham, sys; print(gotham.__file__)"],
        cwd="/",
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (
        Path(out.stdout.strip()).resolve()
        == (ROOT / "src/gotham/__init__.py").resolve()
    )


# ── every stub in the repo is only a stub ────────────────────────────────────


def _stub_files() -> list[Path]:
    out = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in LEGACY_EXCLUDE or "normalization/tests" in rel.as_posix():
            continue
        if "alias_module(" in path.read_text(encoding="utf-8", errors="ignore"):
            out.append(path)
    return sorted(out)


def _stub_target(path: Path) -> str | None:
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


def test_every_alias_stub_contains_nothing_else_and_points_into_gotham():
    bad = []
    for path in _stub_files():
        target = _stub_target(path)
        rel = path.relative_to(ROOT).as_posix()
        if target is None:
            bad.append(f"{rel}: not a pure two-line alias stub")
        elif not target.startswith("gotham."):
            bad.append(f"{rel}: alias target {target!r} is outside gotham")
        elif (
            not (ROOT / "src" / (target.replace(".", "/") + ".py")).is_file()
            and not (ROOT / "src" / target.replace(".", "/") / "__init__.py").is_file()
        ):
            bad.append(f"{rel}: alias target {target!r} does not exist")
    assert not bad, "\n".join(bad)


def test_every_alias_stub_resolves_to_its_target():
    for path in _stub_files():
        rel = path.relative_to(ROOT).with_suffix("")
        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        old = ".".join(parts)
        old = old.removeprefix(
            "normalization.src."
        )  # installed as data_normalization_service
        target = _stub_target(path)
        if target is None:  # reported by the test above
            continue
        assert importlib.import_module(old) is importlib.import_module(target), old
