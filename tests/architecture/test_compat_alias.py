"""Old import paths stay valid during Stage 3 (gotham._compat.alias_module).

A moved module leaves a two-line stub at its old path:

    from gotham._compat import alias_module
    alias_module(__name__, "gotham.domain.periods.fiscal")

Importing the old name then returns the SAME module object as the new name, so
attribute access, ``from old import x`` and ``monkeypatch.setattr("old.x", ...)``
all reach the moved code. Stubs are removed in step S3.17.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from gotham import _compat

from tests.support.moves import PARTIAL_MOVES, ROOT, old_module_name
from tests.support.moves import stub_files as _stub_files
from tests.support.moves import stub_target as _stub_target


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
        old = old_module_name(path)
        target = _stub_target(path)
        if target is None:  # reported by the test above
            continue
        assert importlib.import_module(old) is importlib.import_module(target), old


# ── names cut out of a module that stays ─────────────────────────────────────


@pytest.mark.parametrize(("new", "old"), sorted(PARTIAL_MOVES.items()))
def test_partial_move_old_module_reexports_every_name_as_the_same_object(new, old):
    new_mod = importlib.import_module(new)
    old_mod = importlib.import_module(old)
    defined = [
        name
        for name, obj in vars(new_mod).items()
        if getattr(obj, "__module__", None) == new
        or (name.isupper() or name.lstrip("_").isupper())
    ]
    defined = [n for n in defined if not n.startswith("__")]
    assert defined, new
    missing = [
        n for n in defined if getattr(old_mod, n, None) is not getattr(new_mod, n)
    ]
    assert not missing, f"{old} does not re-export {missing} from {new}"


def test_data_normalization_service_lazy_export():
    import data_normalization_service
    from gotham.application.normalization.service import FinancialNormalizationService

    assert (
        data_normalization_service.FinancialNormalizationService
        is FinancialNormalizationService
    )
    with pytest.raises(AttributeError):
        _ = data_normalization_service.__getattr__("does_not_exist")
