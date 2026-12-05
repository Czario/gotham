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

The tool does NOT edit imports inside the moved file or anywhere else: do that
by hand in the same commit (only import lines may change in a move step).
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


def module_name(path: Path) -> str:
    """``src/gotham/domain/forms.py`` -> ``gotham.domain.forms``."""
    parts = path.with_suffix("").parts
    if parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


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
    if dry_run:
        return actions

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
