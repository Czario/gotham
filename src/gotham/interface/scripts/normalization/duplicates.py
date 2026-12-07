"""Check or resolve duplicate (path, order_key) concept rows.

Moved from ``application/normalization/duplicate_prevention.py`` (CLI code in
the application layer, D-45; moved in the dead-code sweep, D-129). Usage::

    python -m gotham.interface.scripts.normalization.duplicates check --cik ... --statement-type income
    python -m gotham.interface.scripts.normalization.duplicates resolve --cik ... --statement-type income --strategy keep_first
"""

from __future__ import annotations

import logging
import sys

from gotham.application.normalization.duplicate_prevention import (
    DuplicatePreventionManager,
)
from gotham.infrastructure.config.normalization import AppConfig


def main(argv: list[str] | None = None) -> None:
    """Main function for duplicate prevention utilities."""
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    import argparse

    parser = argparse.ArgumentParser(description="Duplicate prevention utilities")
    parser.add_argument(
        "command",
        choices=["check", "resolve", "create-indexes"],
        help="Command to execute",
    )
    parser.add_argument("--cik", help="Company CIK")
    parser.add_argument("--statement-type", help="Statement type")
    parser.add_argument(
        "--strategy",
        default="keep_first",
        choices=["keep_first", "keep_last"],
        help="Resolution strategy for duplicates",
    )

    args = parser.parse_args(argv)

    # Setup logging
    logging.basicConfig(level=logging.INFO)

    # Load configuration
    config = AppConfig.from_env()
    manager = DuplicatePreventionManager(config)

    try:
        if args.command == "check":
            if not args.cik or not args.statement_type:
                print("--cik and --statement-type are required for check command")
                sys.exit(1)

            result = manager.check_for_duplicates(args.cik, args.statement_type)

            print("\nDuplicate Check Results:")
            print(f"Total concepts checked: {result.total_checked}")
            print(f"Duplicates found: {len(result.conflicts)}")

            if result.has_duplicates:
                print("\nConflicts:")
                for i, conflict in enumerate(result.conflicts, 1):
                    print(
                        f"\n{i}. Path: {conflict['path']}, Order: {conflict['order_key']}"
                    )
                    for concept in conflict["concepts"]:
                        print(f"   - {concept['concept']} ({concept['label']})")
            else:
                print("✓ No duplicates found!")

        elif args.command == "resolve":
            if not args.cik or not args.statement_type:
                print("--cik and --statement-type are required for resolve command")
                sys.exit(1)

            resolved = manager.resolve_duplicates(
                args.cik, args.statement_type, args.strategy
            )
            print(
                f"Resolved {resolved} duplicate concepts using strategy: {args.strategy}"
            )

        elif args.command == "create-indexes":
            manager.create_database_indexes()
            print("Database indexes created successfully")

    finally:
        manager.close()


if __name__ == "__main__":
    main()
