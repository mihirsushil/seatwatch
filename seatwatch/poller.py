"""Poller worker: detects 0 -> >0 open-seat transitions and enqueues Redis alert jobs."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from seatwatch.catalog_sync import compute_open_seats, normalize_whitespace
from seatwatch.queue import AlertQueue, SeatOpenJob
from seatwatch.ucsb_client import UCSBApiClient, UCSBApiError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatchedSection:
    """Section metadata for any section currently watched by an active, verified user."""

    quarter: str
    enroll_code: str
    course_id: str
    title: str
    section_code: str
    times: str
    instructor: str
    class_closed: bool
    course_cancelled: bool


@dataclass(frozen=True)
class PollerCycleStats:
    """Summary metrics from a single poller cycle."""

    quarter: str
    pages_fetched: int
    sections_seen: int
    snapshots_inserted: int
    watched_count: int
    jobs_enqueued: int
    fetched_at: datetime


def extract_space_map(
    class_spaces: list[dict[str, Any]],
) -> dict[str, tuple[int | None, int | None]]:
    """Flatten UCSB /v3/classspaceavailability classSpaces into {enrollCode: (enrolled, max)}."""
    by_code: dict[str, tuple[int | None, int | None]] = {}
    for course in class_spaces:
        sections = course.get("classSpaceAvailabilities")
        if not isinstance(sections, list):
            continue
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            code = normalize_whitespace(sec.get("enrollCode"))
            if not code:
                continue
            by_code[code] = (sec.get("enrolledTotal"), sec.get("maxEnroll"))
    return by_code


def detect_openings_and_changes(
    *,
    quarter: str,
    fetched_at: datetime,
    live_spaces: dict[str, tuple[int | None, int | None]],
    latest_snapshots: dict[str, tuple[int | None, int | None, int]],
    section_flags: dict[str, tuple[bool, bool]],
    watched_sections: dict[str, WatchedSection],
) -> tuple[list[tuple[Any, ...]], list[SeatOpenJob]]:
    """Compute changed snapshot rows and 0 -> >0 opening jobs for watched sections."""
    snapshot_rows: list[tuple[Any, ...]] = []
    jobs: list[SeatOpenJob] = []

    for enroll_code, (enrolled_total, max_enroll) in live_spaces.items():
        class_closed, course_cancelled = section_flags.get(enroll_code, (False, False))
        new_open = compute_open_seats(
            enrolled_total=enrolled_total,
            max_enroll=max_enroll,
            class_closed=class_closed,
            course_cancelled=course_cancelled,
        )

        prev = latest_snapshots.get(enroll_code)
        if prev != (enrolled_total, max_enroll, new_open):
            snapshot_rows.append(
                (quarter, enroll_code, enrolled_total, max_enroll, new_open, fetched_at)
            )

        watched = watched_sections.get(enroll_code)
        if watched is None:
            continue

        prev_open = prev[2] if prev is not None else None
        if (prev_open is None or prev_open <= 0) and new_open > 0:
            jobs.append(
                SeatOpenJob(
                    quarter=quarter,
                    enroll_code=enroll_code,
                    course_id=watched.course_id,
                    title=watched.title,
                    section_code=watched.section_code,
                    times=watched.times,
                    instructor=watched.instructor,
                    previous_open_seats=0 if prev_open is None else prev_open,
                    new_open_seats=new_open,
                    seat_detected_at=fetched_at,
                )
            )

    return snapshot_rows, jobs


def find_watched_sections(
    conn: psycopg.Connection[Any],
    quarter: str,
) -> dict[str, WatchedSection]:
    """Load distinct sections with at least one active, verified watch."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT
                s.quarter,
                s.enroll_code,
                s.course_id,
                s.title,
                s.section_code,
                s.times,
                s.instructor,
                s.class_closed,
                s.course_cancelled
            FROM watches w
            JOIN users u ON u.id = w.user_id
            JOIN sections s ON s.quarter = w.quarter AND s.enroll_code = w.enroll_code
            WHERE w.quarter = %s
              AND w.active = TRUE
              AND u.email_verified = TRUE
            """,
            (quarter,),
        )
        rows = cur.fetchall()

    result: dict[str, WatchedSection] = {}
    for row in rows:
        item = (
            WatchedSection(**row)
            if isinstance(row, dict)
            else WatchedSection(
                quarter=row[0],
                enroll_code=row[1],
                course_id=row[2],
                title=row[3],
                section_code=row[4],
                times=row[5],
                instructor=row[6],
                class_closed=row[7],
                course_cancelled=row[8],
            )
        )
        result[item.enroll_code] = item
    return result


def _space_map_from_rows(rows: list[Any]) -> dict[str, tuple[int | None, int | None, int]]:
    """Build {enroll_code: (enrolled_total, max_enroll, open_seats)} from DB rows."""
    return {
        (row["enroll_code"] if isinstance(row, dict) else row[0]): (
            row["enrolled_total"] if isinstance(row, dict) else row[1],
            row["max_enroll"] if isinstance(row, dict) else row[2],
            row["open_seats"] if isinstance(row, dict) else row[3],
        )
        for row in rows
    }


def run_poller_cycle(
    conn: psycopg.Connection[Any],
    client: UCSBApiClient,
    queue: AlertQueue,
    quarter: str,
    *,
    page_size: int = 500,
) -> PollerCycleStats:
    """Execute one space-availability poll, diff snapshots, and enqueue opening alerts."""
    pages = client.fetch_all_space_availability(quarter, page_size=page_size)
    fetched_at = pages.responses[0].fetched_at if pages.responses else datetime.now(UTC)
    live_spaces = extract_space_map(pages.class_spaces)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT enroll_code, enrolled_total, max_enroll, open_seats
            FROM poller_state
            WHERE quarter = %s
            """,
            (quarter,),
        )
        latest_states = _space_map_from_rows(cur.fetchall())

        cur.execute(
            """
            SELECT DISTINCT ON (enroll_code)
                enroll_code, enrolled_total, max_enroll, open_seats
            FROM space_snapshots
            WHERE quarter = %s
            ORDER BY enroll_code, fetched_at DESC, id DESC
            """,
            (quarter,),
        )
        latest_snapshots = _space_map_from_rows(cur.fetchall())

        cur.execute(
            "SELECT enroll_code, class_closed, course_cancelled FROM sections WHERE quarter = %s",
            (quarter,),
        )
        section_flags = {
            (row["enroll_code"] if isinstance(row, dict) else row[0]): (
                bool(row["class_closed"] if isinstance(row, dict) else row[1]),
                bool(row["course_cancelled"] if isinstance(row, dict) else row[2]),
            )
            for row in cur.fetchall()
        }

    watched_sections = find_watched_sections(conn, quarter)
    state_rows, jobs = detect_openings_and_changes(
        quarter=quarter,
        fetched_at=fetched_at,
        live_spaces=live_spaces,
        latest_snapshots=latest_states,
        section_flags=section_flags,
        watched_sections=watched_sections,
    )
    space_rows, _ = detect_openings_and_changes(
        quarter=quarter,
        fetched_at=fetched_at,
        live_spaces=live_spaces,
        latest_snapshots=latest_snapshots,
        section_flags=section_flags,
        watched_sections={},
    )

    # Enqueue before committing poller_state so a crash mid-enqueue does not advance
    # checkpoint state without emitting the opening job (notifier deduplicates retries).
    for job in jobs:
        queue.enqueue(job)

    with conn.cursor() as cur:
        if state_rows:
            cur.executemany(
                """
                INSERT INTO poller_state (
                    quarter, enroll_code, enrolled_total, max_enroll, open_seats, checked_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (quarter, enroll_code) DO UPDATE SET
                    enrolled_total = EXCLUDED.enrolled_total,
                    max_enroll = EXCLUDED.max_enroll,
                    open_seats = EXCLUDED.open_seats,
                    checked_at = EXCLUDED.checked_at
                """,
                state_rows,
            )
        if space_rows:
            cur.executemany(
                """
                INSERT INTO space_snapshots (
                    quarter, enroll_code, enrolled_total, max_enroll, open_seats, fetched_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                space_rows,
            )
    conn.commit()

    return PollerCycleStats(
        quarter=quarter,
        pages_fetched=len(pages.responses),
        sections_seen=len(live_spaces),
        snapshots_inserted=len(state_rows),
        watched_count=len(watched_sections),
        jobs_enqueued=len(jobs),
        fetched_at=fetched_at,
    )


def run_poller_loop(
    conn_factory: Callable[[], psycopg.Connection[Any]],
    client: UCSBApiClient,
    queue: AlertQueue,
    quarter: str,
    *,
    interval_seconds: float = 120.0,
    page_size: int = 500,
    max_cycles: int = 0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Run continuous polling cycles with exponential backoff on transient failures."""
    cycle = 0
    consecutive_errors = 0

    while max_cycles == 0 or cycle < max_cycles:
        cycle += 1
        try:
            with conn_factory() as conn:
                stats = run_poller_cycle(
                    conn, client, queue, quarter, page_size=page_size
                )
            consecutive_errors = 0
            logger.info(
                "Poller cycle=%d quarter=%s sections=%d changed=%d watched=%d enqueued=%d",
                cycle,
                stats.quarter,
                stats.sections_seen,
                stats.snapshots_inserted,
                stats.watched_count,
                stats.jobs_enqueued,
            )
            delay = interval_seconds
        except (UCSBApiError, psycopg.Error) as exc:
            consecutive_errors += 1
            delay = min(interval_seconds * (2 ** min(consecutive_errors, 4)), 900.0)
            logger.warning(
                "Poller cycle=%d failed (%s); retrying in %.1fs",
                cycle,
                exc,
                delay,
            )

        if max_cycles != 0 and cycle >= max_cycles:
            break
        sleep_fn(delay)
