"""Move a module into src/gotham and carry every location-keyed ratchet with it.

    uv run python tools/quality/move.py OLD.py NEW.py [OLD.py NEW.py ...]
    uv run python tools/quality/move.py --dry-run OLD.py NEW.py

For each pair (paths relative to the repo root):

1. ``git mv OLD NEW`` (history follows the file); missing ``__init__.py`` files
   are created for new folders under ``src/gotham``.
2. A stub is written at OLD so the old import path keeps working, as the SAME
   module object (``gotham._compat.alias_module``, decisions D-20).
3. The ratchets keyed by file path are re-keyed from OLD to NEW, never widened:
   ``ruff-baseline.toml``, ``.basedpyright/baseline.json`` and the per-file
   coverage floors in ``tests/coverage_floor.json`` (decisions D-22).

4. Production code that imports OLD (absolute or relative ``from ... import``)
   is rewritten to import NEW: the same module object, so no behavior change,
   but static tools (basedpyright) need the real path (decisions D-23). Tests
   keep the old paths until S3.17. ``from pkg import mod [as x]`` and
   ``import pkg.mod as x`` become ``from newpkg import newmod as <same name>``.
   Forms with no exact rewrite (bare ``import pkg.mod``, which binds ``pkg``;
   ``mod`` among other names) stop the tool BEFORE anything changes.

Relative imports INSIDE the moved file are not rewritten: fix those by hand in
the same commit (only import lines may change in a move step).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUFF_BASELINE = ROOT / "ruff-baseline.toml"
PYRIGHT_BASELINE = ROOT / ".basedpyright" / "baseline.json"
COVERAGE_FLOOR = ROOT / "tests" / "coverage_floor.json"
SRC = Path("src")

STUB = '''"""Moved to ``{new_module}`` (refactor Stage 3). This stub is removed in S3.17."""

from gotham._compat import alias_module

alias_module(__name__, "{new_module}")
'''


# Files never rewritten: tests keep old paths until S3.17; tools are not product code.
REWRITE_EXCLUDE = (
    "tests/",
    "normalization/tests/",
    "tools/",
    ".venv/",
    "build/",
    "dist/",
)


def module_name(path: Path) -> str:
    """``src/gotham/domain/forms.py`` -> ``gotham.domain.forms``."""
    parts = path.with_suffix("").parts
    if parts[0] == "src":
        parts = parts[1:]
    elif parts[:2] == ("normalization", "src"):
        parts = parts[2:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve(path: str, level: int, module: str | None) -> str:
    """Absolute module name of ``from <level dots><module> import`` in ``path``."""
    package = module_name(Path(path)).split(".")
    if not path.endswith("__init__.py"):
        package = package[:-1]
    base = package[: len(package) - (level - 1)] if level > 1 else package
    return ".".join(base + ([module] if module else []))


_FROM = re.compile(
    r"^(?P<indent>[ \t]*)from[ \t]+(?P<dots>\.*)(?P<mod>[\w.]*)[ \t]+import\b", re.M
)
_IMPORT = re.compile(r"^[ \t]*import[ \t]+(?P<mods>[\w., \t]+?)(?:[ \t]*#.*)?$", re.M)


_FROM_MODULE = re.compile(
    r"^(?P<indent>[ \t]*)from[ \t]+(?P<dots>\.*)(?P<mod>[\w.]*)[ \t]+import[ \t]+"
    r"(?P<name>\w+)(?:[ \t]+as[ \t]+(?P<alias>\w+))?(?P<tail>[ \t]*(?:#.*)?)$",
    re.M,
)
_IMPORT_AS = re.compile(
    r"^(?P<indent>[ \t]*)import[ \t]+(?P<mod>[\w.]+)[ \t]+as[ \t]+(?P<alias>\w+)"
    r"(?P<tail>[ \t]*(?:#.*)?)$",
    re.M,
)


def rewrite_source(path: str, source: str, old: str, new: str) -> str:
    """Rewrite imports of module OLD in one file to module NEW.

    - ``from OLD import names`` (absolute or relative) -> ``from NEW import names``
    - ``from PARENT import LEAF [as x]`` and ``import OLD as x`` bind the module
      itself: rewritten to ``from NEWPARENT import NEWLEAF as <same name>``, so
      the same name is bound to the same module object.
    - anything else that binds the module (``import OLD``, which binds the top
      package; ``LEAF`` among other names; a parenthesized list) is refused.
    """
    parent, _, leaf = old.rpartition(".")
    new_parent, _, new_leaf = new.rpartition(".")

    def binding(indent: str, name: str, tail: str) -> str:
        bound = "" if name == new_leaf else f" as {name}"
        return f"{indent}from {new_parent} import {new_leaf}{bound}{tail}"

    def target_of(m: re.Match) -> str | None:
        level, mod = len(m["dots"]), m["mod"] or None
        return _resolve(path, level, mod) if level else mod

    def module_binding(m: re.Match) -> str:
        if target_of(m) == parent and m["name"] == leaf:
            return binding(m["indent"], m["alias"] or leaf, m["tail"])
        return m.group(0)

    def import_as(m: re.Match) -> str:
        if m["mod"] == old:
            return binding(m["indent"], m["alias"], m["tail"])
        return m.group(0)

    source = _FROM_MODULE.sub(module_binding, source)
    source = _IMPORT_AS.sub(import_as, source)

    def repl(m: re.Match) -> str:
        target = target_of(m)
        if target == old:
            return f"{m['indent']}from {new} import"
        if target == parent and re.match(
            rf"[\s(]*(?:\w+\s*,\s*)*{re.escape(leaf)}\b", source[m.end() :]
        ):
            raise SystemExit(
                f"{path}: `from {parent} import {leaf}` with other names binds the"
                " module: rewrite by hand"
            )
        return m.group(0)

    for m in _IMPORT.finditer(source):
        names = [n.strip().split(" as ")[0].strip() for n in m["mods"].split(",")]
        if old in names:
            raise SystemExit(
                f"{path}: `import {old}` binds a package name: rewrite by hand"
            )
    return _FROM.sub(repl, source)


def rewrite_importers(
    old: str,
    new: str,
    root: Path = ROOT,
    skip: tuple[str, ...] = (),
    *,
    write: bool = True,
) -> list[str]:
    """Rewrite imports of module ``old`` in production code; return changed files.

    With ``write=False`` nothing is written: used first, so a refused import
    stops the move before any file is touched.
    """
    files = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.py"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    changed = []
    for rel in files:
        if rel.startswith(REWRITE_EXCLUDE) or rel in skip or not (root / rel).is_file():
            continue
        text = (root / rel).read_text(encoding="utf-8")
        if old.rpartition(".")[2] not in text:
            continue
        new_text = rewrite_source(rel, text, old, new)
        if new_text != text:
            if write:
                (root / rel).write_text(new_text, encoding="utf-8")
            changed.append(rel)
    return changed


def validate(old: Path, new: Path, root: Path = ROOT) -> None:
    if old.suffix != ".py" or new.suffix != ".py":
        raise SystemExit(f"only .py files can be moved: {old} -> {new}")
    if not (root / old).is_file():
        raise SystemExit(f"{old} does not exist")
    if (root / new).exists():
        raise SystemExit(f"{new} already exists")
    if new.parts[:2] != ("src", "gotham"):
        raise SystemExit(f"{new} must be under src/gotham/")
    if old.name == "__init__.py":
        raise SystemExit(f"{old}: move the modules, not the package __init__")


def rekey_ruff(text: str, old: str, new: str) -> str:
    pattern = re.compile(rf'^"{re.escape(old)}" = ', re.M)
    if not pattern.search(text):
        return text
    if re.search(rf'^"{re.escape(new)}" = ', text, re.M):
        raise SystemExit(f"ruff baseline already has an entry for {new}")
    lines = pattern.sub(f'"{new}" = ', text).splitlines(keepends=True)
    # keep the table sorted like the generator writes it
    head = [ln for ln in lines if not ln.startswith('"')]
    body = sorted(ln for ln in lines if ln.startswith('"'))
    return "".join(head) + "".join(body)


def rekey_pyright(data: dict, old: str, new: str) -> dict:
    files = data.get("files", {})
    old_key, new_key = f"./{old}", f"./{new}"
    if old_key in files:
        if new_key in files:
            raise SystemExit(f"type baseline already has an entry for {new}")
        files[new_key] = files.pop(old_key)
    return data


def rekey_coverage(data: dict, old: str, new: str) -> dict:
    files = data.get("files", {})
    if old in files:
        if new in files:
            raise SystemExit(f"coverage floor already has an entry for {new}")
        files[new] = files.pop(old)
    return data


def move(
    old: Path, new: Path, *, dry_run: bool = False, root: Path = ROOT
) -> list[str]:
    validate(old, new, root)
    actions = [f"git mv {old} {new}"]
    inits = []
    folder = new.parent
    while folder != SRC / "gotham" and folder != SRC:
        if not (root / folder / "__init__.py").exists():
            inits.append(folder / "__init__.py")
        folder = folder.parent
    actions += [f"create {p}" for p in reversed(inits)]
    actions.append(f"stub {old} -> {module_name(new)}")
    skip = (old.as_posix(), new.as_posix())
    # check every importer BEFORE changing anything: a refusal leaves no trace
    planned = rewrite_importers(
        module_name(old), module_name(new), root, skip=skip, write=False
    )
    if dry_run:
        return actions + [f"rewrite imports in {rel}" for rel in planned]

    (root / new.parent).mkdir(parents=True, exist_ok=True)
    for init in reversed(inits):
        (root / init).write_text(f'"""{module_name(init.parent)}."""\n')
        subprocess.run(["git", "add", str(init)], cwd=root, check=True)
    subprocess.run(["git", "mv", str(old), str(new)], cwd=root, check=True)
    (root / old).write_text(STUB.format(new_module=module_name(new)))
    subprocess.run(["git", "add", str(old)], cwd=root, check=True)

    ruff = root / RUFF_BASELINE.relative_to(ROOT)
    if ruff.exists():
        ruff.write_text(rekey_ruff(ruff.read_text(), old.as_posix(), new.as_posix()))
    pyright = root / PYRIGHT_BASELINE.relative_to(ROOT)
    if pyright.exists():
        data = rekey_pyright(
            json.loads(pyright.read_text()), old.as_posix(), new.as_posix()
        )
        pyright.write_text(json.dumps(data, indent=4) + "\n")
    cov = root / COVERAGE_FLOOR.relative_to(ROOT)
    if cov.exists():
        data = rekey_coverage(
            json.loads(cov.read_text()), old.as_posix(), new.as_posix()
        )
        cov.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    changed = rewrite_importers(module_name(old), module_name(new), root, skip=skip)
    actions += [f"rewrite imports in {rel}" for rel in changed]
    if changed:
        # a longer module path can push an import past the line length:
        # re-wrap only the files whose import lines were rewritten
        subprocess.run(["ruff", "format", "--quiet", *changed], cwd=root, check=False)
    return actions


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("paths", nargs="+", help="OLD NEW pairs")
    args = ap.parse_args(argv)
    if len(args.paths) % 2:
        ap.error("give OLD NEW pairs")
    pairs = list(zip(args.paths[::2], args.paths[1::2], strict=True))
    for old, new in pairs:
        for action in move(Path(old), Path(new), dry_run=args.dry_run):
            print(action)
    return 0


if __name__ == "__main__":
    sys.exit(main())
