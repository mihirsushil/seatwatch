"""Notifier worker: consumes Redis opening jobs and delivers idempotent email alerts."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from seatwatch.email_sender import (
    GOLD_REGISTRATION_URL,
    EmailSender,
    EmailSendError,
    build_seat_alert_email,
)
from seatwatch.queue import AlertQueue, SeatOpenJob

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatcherTarget:
    """Verified active watch eligible to receive an opening alert."""

    watch_id: int
    email: str
    unsubscribe_token: str
    last_alerted_at: datetime | None


@dataclass(frozen=True)
class NotifierJobStats:
    """Per-job delivery outcome summary."""

    watchers_matched: int
    sent: int
    skipped_cooldown: int
    skipped_duplicate: int
    failed: int


def _load_watchers_for_section(
    conn: psycopg.Connection[Any],
    quarter: str,
    enroll_code: str,
) -> list[WatcherTarget]:
    """Return active verified watchers in deterministic signup order."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.id, u.email, w.unsubscribe_token, w.last_alerted_at
            FROM watches w
            JOIN users u ON u.id = w.user_id
            WHERE w.quarter = %s
              AND w.enroll_code = %s
              AND w.active = TRUE
              AND u.email_verified = TRUE
            ORDER BY w.created_at ASC, w.id ASC
            """,
            (quarter, enroll_code),
        )
        rows = cur.fetchall()

    targets: list[WatcherTarget] = []
    for row in rows:
        if isinstance(row, dict):
            targets.append(
                WatcherTarget(
                    watch_id=int(row["id"]),
                    email=row["email"],
                    unsubscribe_token=row["unsubscribe_token"],
                    last_alerted_at=row["last_alerted_at"],
                )
            )
        else:
            targets.append(
                WatcherTarget(
                    watch_id=int(row[0]),
                    email=row[1],
                    unsubscribe_token=row[2],
                    last_alerted_at=row[3],
                )
            )
    return targets


def _upsert_alert_row(
    cur: psycopg.Cursor[Any],
    *,
    watch_id: int,
    seat_detected_at: datetime,
    status: str,
    sent_at: datetime | None = None,
    error_message: str | None = None,
) -> None:
    cur.execute(
        """
        INSERT INTO alerts (watch_id, seat_detected_at, sent_at, status, error_message)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (watch_id, seat_detected_at) DO UPDATE SET
            sent_at = COALESCE(EXCLUDED.sent_at, alerts.sent_at),
            status = EXCLUDED.status,
            error_message = EXCLUDED.error_message
        """,
        (watch_id, seat_detected_at, sent_at, status, error_message),
    )


def process_alert_job(
    conn: psycopg.Connection[Any],
    email_sender: EmailSender,
    job: SeatOpenJob,
    *,
    app_base_url: str,
    cooldown_minutes: int = 15,
    gold_url: str = GOLD_REGISTRATION_URL,
) -> NotifierJobStats:
    """Deliver at most one alert per watcher per opening and enforce flicker cooldown."""
    detected_at = (
        job.seat_detected_at
        if job.seat_detected_at.tzinfo is not None
        else job.seat_detected_at.replace(tzinfo=UTC)
    )
    targets = _load_watchers_for_section(conn, job.quarter, job.enroll_code)
    cooldown = timedelta(minutes=cooldown_minutes)

    sent = 0
    skipped_cooldown = 0
    skipped_duplicate = 0
    failed = 0

    for target in targets:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT status FROM alerts
                WHERE watch_id = %s AND seat_detected_at = %s
                """,
                (target.watch_id, detected_at),
            )
            existing = cur.fetchone()
            existing_status = (
                (existing["status"] if isinstance(existing, dict) else existing[0])
                if existing is not None
                else None
            )
            if existing_status in {"sent", "skipped_cooldown"}:
                skipped_duplicate += 1
                continue

            if (
                cooldown_minutes > 0
                and target.last_alerted_at is not None
                and (detected_at - target.last_alerted_at) < cooldown
            ):
                _upsert_alert_row(
                    cur,
                    watch_id=target.watch_id,
                    seat_detected_at=detected_at,
                    status="skipped_cooldown",
                )
                conn.commit()
                skipped_cooldown += 1
                continue

        unsubscribe_url = (
            f"{app_base_url.rstrip('/')}/watches/unsubscribe?token={target.unsubscribe_token}"
        )
        message = build_seat_alert_email(
            to_email=target.email,
            course_id=job.course_id,
            title=job.title,
            section_code=job.section_code,
            enroll_code=job.enroll_code,
            times=job.times,
            instructor=job.instructor,
            open_seats=job.new_open_seats,
            unsubscribe_url=unsubscribe_url,
            gold_url=gold_url,
        )

        try:
            email_sender.send(message)
        except EmailSendError as exc:
            with conn.cursor() as cur:
                _upsert_alert_row(
                    cur,
                    watch_id=target.watch_id,
                    seat_detected_at=detected_at,
                    status="failed",
                    error_message=str(exc)[:500],
                )
            conn.commit()
            failed += 1
            continue

        now = datetime.now(UTC)
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE watches
                SET last_alerted_at = GREATEST(COALESCE(last_alerted_at, %s), %s)
                WHERE id = %s
                """,
                (detected_at, detected_at, target.watch_id),
            )
            _upsert_alert_row(
                cur,
                watch_id=target.watch_id,
                seat_detected_at=detected_at,
                sent_at=now,
                status="sent",
            )
        conn.commit()
        sent += 1

    return NotifierJobStats(
        watchers_matched=len(targets),
        sent=sent,
        skipped_cooldown=skipped_cooldown,
        skipped_duplicate=skipped_duplicate,
        failed=failed,
    )


def run_notifier_once(
    conn: psycopg.Connection[Any],
    queue: AlertQueue,
    email_sender: EmailSender,
    *,
    app_base_url: str,
    cooldown_minutes: int = 15,
    timeout_seconds: int = 2,
    max_attempts: int = 3,
) -> NotifierJobStats | None:
    """Pop one job from Redis, process alerts, and ack or retry/DLQ on failures."""
    popped = queue.dequeue(timeout_seconds=timeout_seconds)
    if popped is None:
        return None
    raw_payload, job = popped

    try:
        stats = process_alert_job(
            conn,
            email_sender,
            job,
            app_base_url=app_base_url,
            cooldown_minutes=cooldown_minutes,
        )
    except Exception:
        queue.nack_or_retry(raw_payload, job, max_attempts=max_attempts)
        raise

    if stats.failed > 0:
        outcome = queue.nack_or_retry(raw_payload, job, max_attempts=max_attempts)
        logger.warning(
            "Notifier partial failure course=%s enroll_code=%s failed=%d action=%s",
            job.course_id,
            job.enroll_code,
            stats.failed,
            outcome,
        )
    else:
        queue.ack(raw_payload)
    return stats


def run_notifier_loop(
    conn_factory: Callable[[], psycopg.Connection[Any]],
    queue: AlertQueue,
    email_sender: EmailSender,
    *,
    app_base_url: str,
    cooldown_minutes: int = 15,
    timeout_seconds: int = 5,
    max_jobs: int = 0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Continuously drain jobs from Redis and deliver alerts."""
    processed = 0
    while max_jobs == 0 or processed < max_jobs:
        try:
            with conn_factory() as conn:
                stats = run_notifier_once(
                    conn,
                    queue,
                    email_sender,
                    app_base_url=app_base_url,
                    cooldown_minutes=cooldown_minutes,
                    timeout_seconds=timeout_seconds,
                )
            if stats is not None:
                processed += 1
                logger.info(
                    "Notifier processed job=%d matched=%d sent=%d cooldown=%d failed=%d",
                    processed,
                    stats.watchers_matched,
                    stats.sent,
                    stats.skipped_cooldown,
                    stats.failed,
                )
        except psycopg.Error as exc:
            logger.warning("Notifier DB error (%s); retrying in 5s", exc)
            sleep_fn(5.0)
