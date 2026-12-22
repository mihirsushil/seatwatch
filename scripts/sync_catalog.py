"""CLI script to apply SQL migrations and sync UCSB sections into PostgreSQL."""

from __future__ import annotations

import argparse
import sys

import psycopg

from seatwatch.catalog_sync import sync_quarter_catalog
from seatwatch.config import ConfigError, load_settings, validate_quarter
from seatwatch.db import apply_migrations
from seatwatch.ucsb_client import UCSBApiClient, UCSBApiError


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for catalog sync CLI."""
    parser = argparse.ArgumentParser(
        description="Sync UCSB class sections for a quarter into PostgreSQL."
    )
    parser.add_argument(
        "--quarter",
        help="Academic quarter in YYYYQ format (defaults to UCSB_DEFAULT_QUARTER).",
    )
    parser.add_argument(
        "--subject",
        help="Optional UCSB subject code (e.g. MATH). Omit to sync the full quarter.",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=500,
        help="Courses requested per API page (default: 500).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Apply migrations and run UCSB catalog sync."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.page_size < 1:
        parser.error("--page-size must be >= 1.")

    try:
        settings = load_settings(require_ucsb_key=True)
        quarter = validate_quarter(args.quarter or settings.ucsb_default_quarter)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    database_url = settings.database_url.get_secret_value()
    applied = apply_migrations(database_url)
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")

    try:
        with (
            psycopg.connect(database_url) as conn,
            UCSBApiClient(
                settings.require_ucsb_api_key(),
                base_url=settings.ucsb_base_url,
                timeout_seconds=settings.ucsb_timeout_seconds,
            ) as client,
        ):
            stats = sync_quarter_catalog(
                conn,
                client,
                quarter,
                subject_code=args.subject,
                page_size=args.page_size,
            )
    except (UCSBApiError, psycopg.Error) as exc:
        print(f"Catalog sync failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"Synced quarter={stats.quarter}: pages={stats.pages_fetched} "
        f"courses={stats.courses_fetched} sections_upserted={stats.sections_upserted} "
        f"snapshots_inserted={stats.snapshots_inserted}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
