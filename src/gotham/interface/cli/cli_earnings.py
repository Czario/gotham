"""8-K/6-K dispatch and run-report helpers (D-145)."""

import argparse
import sys
from pathlib import Path
from typing import Any, List, Optional, Sequence

from gotham.domain.forms import (
    canonicalize_statement_type,
    normalize_quarter,
)


def _collect_company_tokens(args: argparse.Namespace) -> list[str]:
    """Collect raw ticker/CIK tokens from ``--companies`` and/or ``--file``."""
    import re as _re
    from pathlib import Path

    tokens: list[str] = []
    if args.companies:
        tokens.extend(t.strip() for t in args.companies if t and t.strip())
    if args.file:
        fpath = Path(args.file)
        if not fpath.exists():
            print(f"❌ Companies file not found: {args.file}")
            sys.exit(1)
        for raw_line in fpath.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            tokens.extend(t for t in _re.split(r"[,\s]+", line) if t)
    return tokens


def _dispatch_earnings_cli(
    args: argparse.Namespace,
    raw_argv: Sequence[str],
    *,
    earnings_forms: Optional[List[str]] = None,
    override_tokens: Optional[List[str]] = None,
    force_latest_single: Optional[bool] = None,
) -> None:
    """Dispatch 8-K/6-K earnings runs (live latest or historical backfill)."""
    import re as _re

    if args.failures:
        from gotham.interface.cli.earnings_failures import main as failures_main

        fail_argv: list[str] = []
        if args.companies:
            fail_argv.extend(["--ticker", *args.companies])
        failures_main(fail_argv)
        return

    tokens = (
        list(override_tokens)
        if override_tokens is not None
        else _collect_company_tokens(args)
    )
    if not tokens:
        print(
            "❌ Earnings mode requires --companies TICKER/CIK [...] or --file FILE (or --failures)"
        )
        sys.exit(1)

    ciks = [t.zfill(10) for t in tokens if _re.fullmatch(r"\d{1,10}", t)]
    tickers = [t.upper() for t in tokens if not _re.fullmatch(r"\d{1,10}", t)]

    forms = list(earnings_forms) if earnings_forms else ["8-K"]

    stmt_arg: Optional[str] = None
    if args.statement:
        stmt_parts = []
        for part in str(args.statement).split(","):
            part = part.strip()
            if part:
                stmt_parts.append(canonicalize_statement_type(part))
        if stmt_parts:
            stmt_arg = ",".join(stmt_parts)

    quarter_num: Optional[int] = None
    if args.fiscal_quarter:
        q_norm = normalize_quarter(args.fiscal_quarter)  # e.g. 'Q2'
        quarter_num = int(q_norm[1:])

    year_explicit = any(a == "--year" or a.startswith("--year=") for a in raw_argv)
    # Decide single-latest live run vs. multi-filing backfill:
    # - --latest, --url, or --earnings (without period/year filters) → single latest live run
    # - --form 6-K / --form 8-K (without --latest/--url) → backfill from --year (default 2010) to now
    if force_latest_single is not None:
        run_single_live = force_latest_single
    elif args.url or getattr(args, "pdf", None):
        run_single_live = True
    elif args.latest:
        run_single_live = True
    elif args.earnings and not (
        year_explicit
        or args.end_year is not None
        or args.fiscal_year is not None
        or quarter_num is not None
        or args.upsert
        or args.replace
        or (args.accession is not None and len(args.accession) > 1)
    ):
        run_single_live = True
    else:
        run_single_live = False

    if not run_single_live:
        from gotham.interface.cli.earnings_backfill import main as backfill_main

        if ciks and tickers:
            print(
                "❌ Earnings backfill accepts either tickers or CIKs in one command (not mixed)"
            )
            sys.exit(1)
        bf_argv: list[str] = []
        if tickers:
            bf_argv.extend(["--ticker", *tickers])
        else:
            bf_argv.extend(["--cik", *ciks])
        for form in forms:
            bf_argv.extend(["--form", form])
        # Default --year is 2010 unless --fiscal-year pins a specific year
        if args.fiscal_year is None:
            bf_argv.extend(["--from-year", str(args.year)])
        elif year_explicit:
            bf_argv.extend(["--from-year", str(args.year)])
        if args.end_year is not None:
            bf_argv.extend(["--to-year", str(args.end_year)])
        if args.fiscal_year is not None:
            bf_argv.extend(["--fiscal-year", str(args.fiscal_year)])
        if quarter_num is not None:
            bf_argv.extend(["--fiscal-quarter", str(quarter_num)])
        if args.latest:
            bf_argv.append("--latest")
        if args.accession:
            bf_argv.extend(["--accession", *args.accession])
        if stmt_arg:
            bf_argv.extend(["--statements", stmt_arg])
        if args.upsert:
            bf_argv.append("--upsert")
        if args.replace:
            bf_argv.append("--replace")
        if args.guidance_only:
            bf_argv.append("--guidance-only")
        if args.dry_run:
            bf_argv.append("--dry-run")
        if args.verbose or args.debug:
            bf_argv.append("-v")
        backfill_main(bf_argv)
        return

    from gotham.interface.cli.earnings import main as earnings_main

    e_argv: list[str] = []
    if tickers:
        e_argv.extend(["--ticker", *tickers])
    if ciks:
        e_argv.extend(["--cik", *ciks])
    if forms:
        e_argv.extend(["--form", forms[0]])
    if args.url:
        e_argv.extend(["--filing-url", args.url])
    if getattr(args, "pdf", None):
        e_argv.extend(["--pdf", str(Path(args.pdf).expanduser().resolve())])
    if args.accession:
        e_argv.extend(["--accession", args.accession[0]])
    if args.quarterly_only:
        e_argv.append("--quarterly-only")
    if args.guidance_only:
        e_argv.append("--guidance-only")
    if args.upsert:
        e_argv.append("--upsert")
    if args.replace:
        e_argv.append("--replace")
    if stmt_arg:
        e_argv.extend(["--statements", stmt_arg])
    if args.dry_run:
        e_argv.append("--dry-run")
    if args.verbose or args.debug:
        e_argv.append("-v")
    earnings_main(e_argv)


def _run_mode_label(args: argparse.Namespace) -> str:
    """Return a concise mode string for the persisted run report."""
    parts: list[str] = []
    if getattr(args, "guidance_only", False):
        parts.append("guidance_only")
    if getattr(args, "replace", False):
        parts.append("replace")
    elif getattr(args, "upsert", False):
        parts.append("upsert")
    if getattr(args, "latest", False):
        parts.append("latest")
    return "+".join(parts) if parts else "default"


def _safe_get_report_db() -> Any:
    """Return ``normalize_data`` DB handle, or None if unavailable."""
    try:
        from gotham.infrastructure.storage.mongo.client import get_database

        return get_database()
    except Exception:
        return None
