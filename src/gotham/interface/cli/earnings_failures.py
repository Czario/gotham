"""``uv run earnings-failures``: failed runs from the run records (OBS-3, D-82).

Reads ``pipeline_runs``, which both workers write for every job's terminal
state (before D-82 this read a collection nothing wrote, DEAD-11), and groups
the failures by error kind so recurring problems stand out.

Usage examples::

    uv run earnings-failures                          # failed earnings runs
    uv run earnings-failures --ticker MSFT AAPL       # specific tickers
    uv run earnings-failures --days 30                # last 30 days only
    uv run earnings-failures --status dead_lettered   # one outcome only
    uv run earnings-failures --pipeline all           # earnings and filings
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from rich.console import Console
from rich.table import Table

from gotham.application.reporting.run_records import FAILED_OUTCOMES

console = Console()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="earnings-failures",
        description="Report failed worker runs (pipeline_runs in MongoDB).",
    )
    parser.add_argument(
        "--ticker",
        nargs="+",
        metavar="TICKER",
        help="Filter to one or more tickers (e.g. MSFT AAPL).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        metavar="N",
        help="Only include runs that ended in the last N days.",
    )
    parser.add_argument(
        "--status",
        choices=list(FAILED_OUTCOMES),
        default=None,
        help="Filter by run outcome. Omit to show every failed outcome.",
    )
    parser.add_argument(
        "--pipeline",
        choices=["earnings", "filings", "all"],
        default="earnings",
        help="Which worker's runs to report (default: earnings).",
    )
    parser.add_argument(
        "--detail",
        action="store_true",
        help="Show full error texts, not just their kind.",
    )
    return parser.parse_args(argv)


def _build_query(args: argparse.Namespace) -> dict[str, Any]:
    query: dict[str, Any] = {}
    if args.pipeline != "all":
        query["pipeline"] = args.pipeline
    query["outcome"] = args.status or {"$in": list(FAILED_OUTCOMES)}
    if args.ticker:
        tickers = [t.upper() for t in args.ticker]
        query["ticker"] = {"$in": tickers} if len(tickers) > 1 else tickers[0]
    if args.days:
        query["ended"] = {
            "$gte": datetime.now(timezone.utc) - timedelta(days=args.days)
        }
    return query


def _error_kind(error: Optional[str]) -> str:
    """The error's type name (``Name: ...``), else its text up to a colon."""
    if not error:
        return "unknown"
    head = str(error).split(":", 1)[0].strip()
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", head) and head[:1].isupper():
        return head
    return head[:60] or "unknown"


def _default_store() -> Any:
    from gotham.infrastructure.observability.run_store import MongoRunStore
    from gotham.infrastructure.storage.mongo.client import get_database

    return MongoRunStore(get_database())


def main(argv: list[str] | None = None, *, store: Any = None) -> None:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    args = _parse_args(argv)
    query = _build_query(args)

    try:
        docs = list((store or _default_store()).find(query))
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]MongoDB error:[/red] {exc}")
        sys.exit(1)

    if not docs:
        console.print("[green]No failed runs found.[/green]")
        return

    table = Table(title=f"Failed runs ({len(docs)})", show_lines=args.detail)
    table.add_column("Ticker", style="bold cyan", no_wrap=True)
    table.add_column("Pipeline", no_wrap=True)
    table.add_column("Outcome", no_wrap=True)
    table.add_column("Ended (UTC)", no_wrap=True)
    table.add_column("Attempts", justify="right")
    table.add_column("Error", overflow="fold")
    totals: dict[str, int] = defaultdict(int)
    tickers_by_kind: dict[str, set[str]] = defaultdict(set)
    for doc in docs:
        ticker = str(doc.get("ticker") or "?")
        outcome = str(doc.get("outcome") or "?")
        ended = doc.get("ended")
        kind = _error_kind(doc.get("error"))
        totals[kind] += 1
        tickers_by_kind[kind].add(ticker)
        style = "red" if outcome == "dead_lettered" else "yellow"
        table.add_row(
            ticker,
            str(doc.get("pipeline") or "?"),
            f"[{style}]{outcome}[/{style}]",
            ended.strftime("%Y-%m-%d %H:%M") if ended else "?",
            str(doc.get("attempts") or 0),
            str(doc.get("error") or "—") if args.detail else kind,
        )
    console.print(table)

    console.print()
    agg = Table(title="Error kinds (all runs above)")
    agg.add_column("Error kind", style="bold")
    agg.add_column("Runs", justify="right")
    agg.add_column("Tickers")
    for kind, count in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0])):
        agg.add_row(kind, str(count), ", ".join(sorted(tickers_by_kind[kind])))
    console.print(agg)


if __name__ == "__main__":
    main()
