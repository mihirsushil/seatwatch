"""Worker process entrypoint: consumes Redis alert jobs and sends emails."""

from __future__ import annotations

import argparse
import logging
import sys

import psycopg

from seatwatch.config import ConfigError, load_settings
from seatwatch.db import apply_migrations
from seatwatch.email_sender import build_email_sender
from seatwatch.notifier import run_notifier_loop
from seatwatch.queue import RedisAlertQueue


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the SeatWatch email notifier worker.")
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=0,
        help="Max jobs to process before exiting; 0 runs continuously (default: 0).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=5,
        help="BLMOVE blocking wait timeout in seconds (default: 5).",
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
        settings = load_settings(require_ucsb_key=False)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    database_url = settings.database_url.get_secret_value()
    apply_migrations(database_url)

    queue = RedisAlertQueue(settings.redis_url.get_secret_value())
    reclaimed = queue.reclaim_processing()
    if reclaimed:
        logging.getLogger(__name__).info("Reclaimed %d in-flight jobs on startup", reclaimed)

    email_sender = build_email_sender(settings)
    try:
        run_notifier_loop(
            lambda: psycopg.connect(database_url),
            queue,
            email_sender,
            app_base_url=settings.app_base_url,
            cooldown_minutes=settings.alert_cooldown_minutes,
            timeout_seconds=args.timeout,
            max_jobs=args.max_jobs,
        )
    except KeyboardInterrupt:
        print("\nNotifier stopped.")
    finally:
        queue.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
