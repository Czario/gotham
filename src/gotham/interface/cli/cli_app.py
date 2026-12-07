"""Build ``SECDataScraperApp`` from parsed ``main`` arguments (D-145)."""

import argparse
from typing import List, Optional

from gotham.interface.cli.progress_ui import (
    ProgressManager,
)
from gotham.interface.cli.scraper_app import SECDataScraperApp


def build_scraper_app(
    args: argparse.Namespace,
    *,
    fiscal_quarter: Optional[str],
    target_statement: Optional[str],
    html_download_path: str,
    progress: ProgressManager,
    latest: bool,
    target_forms: Optional[List[str]] = None,
) -> SECDataScraperApp:
    return SECDataScraperApp(
        start_year=args.year,
        end_year=args.end_year,
        enable_dimensions=not args.no_dimensions,
        target_fiscal_year=args.fiscal_year,
        target_fiscal_quarter=fiscal_quarter,
        target_statement=target_statement,
        reload=args.upsert or args.replace,
        replace=args.replace,
        latest=latest,
        html_download_path=html_download_path,
        enable_reconciliation=not args.no_reconciliation,
        no_new_concept=args.no_new_concept,
        enable_restatements=not getattr(args, "no_restated", False),
        guidance_only=args.guidance_only,
        target_forms=target_forms,
        progress=progress,
    )
