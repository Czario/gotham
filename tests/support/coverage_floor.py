"""Per-package coverage report + ratchet ("floor that must never go down").

    python -m tests.support.coverage_floor            # report + check
    python -m tests.support.coverage_floor --update   # raise the floor (never lowers)

Reads ``.coverage`` written by ``pytest --cov``.  The floor lives in
``tests/coverage_floor.json`` (committed).  A package below its floor, or a
total below the total floor, fails the check.  ``--update`` only moves floors
UP; lowering one requires editing the JSON by hand in a reviewed commit, with a
reason in docs/refactor/decisions.md.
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
    stmts: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [covered, total]
    for f in cov.get_data().measured_files():
        rel = (
            str(Path(f).resolve().relative_to(ROOT))
            if f.startswith(str(ROOT))
            else None
        )
        if rel is None or "/tests/" in f:
            continue
        try:
            _, statements, _, missing, _ = cov.analysis2(f)
        except coverage.CoverageException:
            continue
        pkg = _package_of(rel)
        stmts[pkg][0] += len(statements) - len(missing)
        stmts[pkg][1] += len(statements)
    pkgs = {
        k: {
            "covered": c,
            "statements": t,
            "percent": round(100 * c / t, 1) if t else 100.0,
        }
        for k, (c, t) in sorted(stmts.items())
    }
    cov_total = sum(v["covered"] for v in pkgs.values())
    total = sum(v["statements"] for v in pkgs.values())
    return {
        "total": round(100 * cov_total / total, 1) if total else 100.0,
        "packages": pkgs,
    }


def raised_floor(m: dict, floor: dict) -> dict:
    """Return the floor raised to the measured values; it never lowers.

    A package with no statements gets no new floor: an empty package (e.g. a
    new ``src/gotham`` layer) measures 100%, and that floor would block the first
    code moved into it. Floors already recorded are always kept.
    """
    old = floor.get("packages", {})
    packages = {
        p: max(v["percent"], old.get(p, 0))
        for p, v in m["packages"].items()
        if v["statements"] or p in old
    }
    for p, fl in old.items():  # keep floors for packages not measured
        packages.setdefault(p, fl)
    return {"total": max(m["total"], floor.get("total", 0)), "packages": packages}


def _risk_key(pkg: str) -> tuple[int, str]:
    for i, prefix in enumerate(RISK_ORDER):
        if pkg.startswith(prefix):
            return (i, pkg)
    return (len(RISK_ORDER), pkg)


def report(m: dict, floor: dict) -> str:
    lines = [f"{'package':48} {'stmts':>7} {'cover':>7} {'floor':>7}", "-" * 72]
    for pkg in sorted(m["packages"], key=_risk_key):
        v = m["packages"][pkg]
        fl = floor.get("packages", {}).get(pkg)
        lines.append(
            f"{pkg:48} {v['statements']:7d} {v['percent']:6.1f}% {('' if fl is None else f'{fl:.1f}%'):>7}"
        )
    lines.append("-" * 72)
    lines.append(
        f"{'TOTAL':48} {'':7} {m['total']:6.1f}% {floor.get('total', 0):6.1f}%"
    )
    return "\n".join(lines)


def check(m: dict, floor: dict) -> list[str]:
    errs = []
    if m["total"] + TOLERANCE < floor.get("total", 0):
        errs.append(f"TOTAL {m['total']}% < floor {floor['total']}%")
    for pkg, fl in floor.get("packages", {}).items():
        got = m["packages"].get(pkg, {}).get("percent")
        if got is None:
            errs.append(
                f"{pkg}: no longer measured (floor {fl}%) — update the floor deliberately"
            )
        elif got + TOLERANCE < fl:
            errs.append(f"{pkg}: {got}% < floor {fl}%")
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
