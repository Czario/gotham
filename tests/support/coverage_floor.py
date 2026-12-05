"""Coverage report + ratchet ("floor that must never go down").

    python -m tests.support.coverage_floor            # report + check
    python -m tests.support.coverage_floor --update   # raise the floor (never lowers)

Reads ``.coverage`` written by ``pytest --cov``.  The floor lives in
``tests/coverage_floor.json`` (committed): one floor per source FILE plus a
total.  A file below its floor, or a total below the total floor, fails the
check.  Floors are per file (not per package) so that moving a file keeps its
floor: ``tools/quality/move.py`` re-keys it (decisions D-22).  A floor whose
file no longer exists fails the check until ``--update`` records the deletion.
``--update`` only moves floors UP; lowering one requires editing the JSON by
hand in a reviewed commit, with a reason in docs/refactor/decisions.md.

The per-package table is a report only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import coverage

ROOT = Path(__file__).resolve().parents[2]
FLOOR_FILE = ROOT / "tests" / "coverage_floor.json"
TOLERANCE = 0.05  # percentage points, absorbs float noise only

# Riskiest areas first (docs/refactor/01-audit.md risk ranking).
RISK_ORDER = [
    "earnings_agents/agent",
    "earnings_agents/integrations",
    "earnings_agents/nodes",
    "filings_agent/agent",
    "filings_agent/nodes",
    "filings_agent/tools",
    "normalization/data_normalization_service",
    "db",
    "workers",
    "shared",
]


def _package_of(rel: str) -> str:
    parts = Path(rel).parts
    if parts[0] == "normalization":
        # normalization/src/data_normalization_service/<sub>/...
        return (
            "/".join(("normalization",) + parts[2:4])
            if len(parts) > 4
            else "normalization/" + parts[2]
        )
    if parts[0] == "src":
        # src/gotham/<layer>[/<subpackage>]/...
        if len(parts) > 4:
            return "/".join(parts[1:4])
        return "/".join(parts[1:3]) if len(parts) == 4 else "gotham"
    if parts[0] in ("earnings_agents", "filings_agent") and len(parts) > 2:
        return "/".join(parts[:2])
    if len(parts) == 1:
        return "(root scripts)"
    return parts[0]


def measure() -> dict:
    cov = coverage.Coverage(data_file=str(ROOT / ".coverage"))
    cov.load()
    files: dict[str, dict] = {}
    for f in cov.get_data().measured_files():
        rel = (
            Path(f).resolve().relative_to(ROOT).as_posix()
            if f.startswith(str(ROOT))
            else None
        )
        if rel is None or "/tests/" in f:
            continue
        try:
            _, statements, _, missing, _ = cov.analysis2(f)
        except coverage.CoverageException:
            continue
        files[rel] = _stats(len(statements) - len(missing), len(statements))
    return summarize(files)


def _stats(covered: int, statements: int) -> dict:
    return {
        "covered": covered,
        "statements": statements,
        "percent": round(100 * covered / statements, 1) if statements else 100.0,
    }


def summarize(files: dict[str, dict]) -> dict:
    """Per-file stats -> {"total", "packages", "files"}."""
    stmts: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [covered, total]
    for rel, v in files.items():
        pkg = _package_of(rel)
        stmts[pkg][0] += v["covered"]
        stmts[pkg][1] += v["statements"]
    cov_total = sum(v["covered"] for v in files.values())
    total = sum(v["statements"] for v in files.values())
    return {
        "total": round(100 * cov_total / total, 1) if total else 100.0,
        "packages": {k: _stats(c, n) for k, (c, n) in sorted(stmts.items())},
        "files": dict(sorted(files.items())),
    }


def raised_floor(m: dict, floor: dict, root: Path = ROOT) -> dict:
    """Return the floor raised to the measured values; it never lowers.

    * A measured file gets ``max(current, old floor)``.
    * A file with no statements gets no new floor (an empty ``__init__`` or a
      new, empty layer measures 100%).
    * A recorded floor whose file no longer exists is dropped: running
      ``--update`` is how a deliberate deletion is recorded.
    * Other recorded floors are kept.
    """
    old = floor.get("files", {})
    files = {
        f: max(v["percent"], old.get(f, 0))
        for f, v in m["files"].items()
        if v["statements"] or f in old
    }
    for f, fl in old.items():
        if f not in files and (root / f).exists():
            files[f] = fl
    return {
        "total": max(m["total"], floor.get("total", 0)),
        "files": dict(sorted(files.items())),
    }


def _risk_key(pkg: str) -> tuple[int, str]:
    for i, prefix in enumerate(RISK_ORDER):
        if pkg.startswith(prefix):
            return (i, pkg)
    return (len(RISK_ORDER), pkg)


def report(m: dict, floor: dict) -> str:
    lines = [
        f"{'package (report only; floors are per file)':48} {'stmts':>7} {'cover':>7}",
        "-" * 64,
    ]
    for pkg in sorted(m["packages"], key=_risk_key):
        v = m["packages"][pkg]
        lines.append(f"{pkg:48} {v['statements']:7d} {v['percent']:6.1f}%")
    lines.append("-" * 64)
    lines.append(
        f"{'TOTAL':48} {'':7} {m['total']:6.1f}%   floor {floor.get('total', 0):.1f}%"
    )
    return "\n".join(lines)


def check(m: dict, floor: dict, root: Path = ROOT) -> list[str]:
    errs = []
    if m["total"] + TOLERANCE < floor.get("total", 0):
        errs.append(f"TOTAL {m['total']}% < floor {floor['total']}%")
    for f, fl in floor.get("files", {}).items():
        got = m["files"].get(f)
        if got is None:
            if not (root / f).exists():
                errs.append(
                    f"{f}: file is gone (floor {fl}%). Moved? use tools/quality/move.py. "
                    "Deleted on purpose? run `make coverage-floor-update`."
                )
            continue  # exists but not measured (e.g. now only a stub): nothing to check
        if got["percent"] + TOLERANCE < fl:
            errs.append(f"{f}: {got['percent']}% < floor {fl}%")
    return errs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--update",
        action="store_true",
        help="raise floors to current values (never lowers)",
    )
    args = ap.parse_args(argv)
    m = measure()
    floor = json.loads(FLOOR_FILE.read_text()) if FLOOR_FILE.exists() else {}
    print(report(m, floor))
    if args.update:
        new = raised_floor(m, floor)
        FLOOR_FILE.write_text(json.dumps(new, indent=2, sort_keys=True) + "\n")
        print(f"\nfloor written to {FLOOR_FILE.relative_to(ROOT)}")
        return 0
    errs = check(m, floor)
    if errs:
        print("\nCOVERAGE BELOW FLOOR:\n  " + "\n  ".join(errs))
        return 1
    print("\ncoverage floor: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
