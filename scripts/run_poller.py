"""Worker process entrypoint: polls UCSB space availability and queues alert jobs."""

from __future__ import annotations

import argparse
import logging
import sys

import psycopg

from seatwatch.config import ConfigError, load_settings, validate_quarter
from seatwatch.db import apply_migrations
from seatwatch.poller import run_poller_loop
from seatwatch.queue import RedisAlertQueue
from seatwatch.ucsb_client import UCSBApiClient


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the SeatWatch UCSB poller worker.")
    parser.add_argument("--quarter", help="Quarter in YYYYQ format (defaults to config).")
    parser.add_argument("--interval", type=float, help="Seconds between poll cycles.")
    parser.add_argument("--page-size", type=int, default=500, help="API pageSize (default: 500).")
    parser.add_argument(
        "--cycles",
        type=int,
        default=0,
        help="Max poll cycles before exiting; 0 runs continuously (default: 0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings = load_settings(require_ucsb_key=True)
        quarter = validate_quarter(args.quarter or settings.ucsb_default_quarter)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    database_url = settings.database_url.get_secret_value()
    apply_migrations(database_url)
    interval = args.interval or settings.poll_interval_seconds

    queue = RedisAlertQueue(settings.redis_url.get_secret_value())
    try:
        with UCSBApiClient(
            settings.require_ucsb_api_key(),
            base_url=settings.ucsb_base_url,
            timeout_seconds=settings.ucsb_timeout_seconds,
        ) as client:
            run_poller_loop(
                lambda: psycopg.connect(database_url),
                client,
                queue,
                quarter,
                interval_seconds=interval,
                page_size=args.page_size,
                max_cycles=args.cycles,
            )
    except KeyboardInterrupt:
        print("\nPoller stopped.")
    finally:
        queue.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
