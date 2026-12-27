"""Unit and Postgres/Redis end-to-end tests for Week 3 watches, poller, and notifier."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import RedisError

from seatwatch.api import create_app
from seatwatch.catalog_sync import sync_quarter_catalog
from seatwatch.config import Settings
from seatwatch.db import apply_migrations
from seatwatch.email_sender import MemoryEmailSender, build_seat_alert_email
from seatwatch.notifier import process_alert_job, run_notifier_once
from seatwatch.poller import WatchedSection, detect_openings_and_changes, run_poller_cycle
from seatwatch.queue import RedisAlertQueue, SeatOpenJob
from seatwatch.ucsb_client import UCSBApiClient

DEFAULT_DEV_DB_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://seatwatch:seatwatch@localhost:5432/seatwatch",
)
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")


def _test_db_url() -> tuple[str, str]:
    explicit = os.getenv("TEST_DATABASE_URL")
    if explicit:
        return DEFAULT_DEV_DB_URL, explicit
    parsed = urlparse(DEFAULT_DEV_DB_URL)
    return DEFAULT_DEV_DB_URL, urlunparse(parsed._replace(path="/seatwatch_test"))


@pytest.fixture
def pg_url() -> Iterator[str]:
    admin_url, test_url = _test_db_url()
    test_db_name = urlparse(test_url).path.lstrip("/") or "seatwatch_test"
    try:
        with psycopg.connect(admin_url, connect_timeout=2, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (test_db_name,))
                if cur.fetchone() is None:
                    cur.execute(f'CREATE DATABASE "{test_db_name}"')
    except psycopg.Error as exc:
        pytest.skip(f"PostgreSQL not reachable at {admin_url}: {exc}")

    apply_migrations(test_url)
    with psycopg.connect(test_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE alerts, watches, users, space_snapshots, poller_state, sections "
                "RESTART IDENTITY"
            )
        conn.commit()
    yield test_url


@pytest.fixture
def redis_queue() -> Iterator[RedisAlertQueue]:
    client = Redis.from_url(DEFAULT_REDIS_URL, decode_responses=True)
    try:
        client.ping()
    except RedisError as exc:
        pytest.skip(f"Redis not reachable at {DEFAULT_REDIS_URL}: {exc}")

    prefix = f"seatwatch:test:{uuid.uuid4().hex[:8]}"
    queue = RedisAlertQueue(DEFAULT_REDIS_URL, prefix=prefix, client=client)
    try:
        yield queue
    finally:
        client.delete(queue.queue_key, queue.processing_key, queue.dlq_key)
        queue.close()


def _watched(code: str, *, closed: bool = False) -> WatchedSection:
    return WatchedSection(
        quarter="20271",
        enroll_code=code,
        course_id="MATH 2B",
        title="CALC W/ ALG & TRIG",
        section_code="0100",
        times="TR 12:30-13:45",
        instructor="PORTER M J",
        class_closed=closed,
        course_cancelled=False,
    )


def test_detect_openings_and_changes_handles_transitions_and_closed_guard() -> None:
    now = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)
    snapshots, jobs = detect_openings_and_changes(
        quarter="20271",
        fetched_at=now,
        live_spaces={
            "29041": (144, 145),  # 0 -> 1 opening
            "29058": (23, 24),    # -1 -> 1 over-enrolled opening
            "29066": (10, 25),    # 5 -> 15 already open, no alert
            "29074": (25, 25),    # 1 -> 0 closed, no alert
            "00455": (None, 40),  # class_closed=True -> stays 0, no alert
            "99999": (10, 20),    # watched unseen open section -> alert
            "88888": (10, 20),    # unwatched unseen open section -> no alert
        },
        latest_snapshots={
            "29041": (145, 145, 0),
            "29058": (25, 24, 0),
            "29066": (20, 25, 5),
            "29074": (24, 25, 1),
            "00455": (None, 40, 0),
        },
        section_flags={"00455": (True, False)},
        watched_sections={
            "29041": _watched("29041"),
            "29058": _watched("29058"),
            "29066": _watched("29066"),
            "29074": _watched("29074"),
            "00455": _watched("00455", closed=True),
            "99999": _watched("99999"),
        },
    )

    assert len(snapshots) == 6
    assert [(job.enroll_code, job.new_open_seats) for job in jobs] == [
        ("29041", 1),
        ("29058", 1),
        ("99999", 10),
    ]


def _seed_full_math_section(pg_url: str) -> None:
    payload = {
        "pageNumber": 1,
        "pageSize": 500,
        "total": 1,
        "classes": [
            {
                "quarter": "20271",
                "courseId": "MATH      2B ",
                "title": "CALC W/ ALG & TRIG",
                "subjectArea": "MATH    ",
                "objLevelCode": "U",
                "unitsFixed": 5.0,
                "classSections": [
                    {
                        "enrollCode": "29041",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": 145,
                        "maxEnroll": 145,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {"days": " T R   ", "beginTime": "12:30", "endTime": "13:45"}
                        ],
                        "instructors": [
                            {"instructor": "PORTER M J", "functionCode": "Teaching and in charge"}
                        ],
                    }
                ],
            }
        ],
    }
    api = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        ),
    )
    with psycopg.connect(pg_url) as conn:
        sync_quarter_catalog(conn, api, "20271")


def test_end_to_end_watch_confirm_poll_flicker_and_unsubscribe(
    pg_url: str,
    redis_queue: RedisAlertQueue,
) -> None:
    _seed_full_math_section(pg_url)
    sender = MemoryEmailSender()
    settings = Settings(
        database_url=pg_url,
        app_base_url="http://127.0.0.1:8000",
        web_base_url="http://localhost:3000",
        alert_cooldown_minutes=15,
    )
    app = create_app(settings, email_sender=sender)

    # 1. Create watch -> verification email sent; unverified watch must NOT alert yet.
    with TestClient(app) as client:
        res = client.post(
            "/watches",
            json={"email": "Student@UCSB.edu ", "quarter": "20271", "enroll_code": "29041"},
        )
        assert res.status_code == 201
        body = res.json()
        assert body["email"] == "student@ucsb.edu"
        assert body["email_verified"] is False
        assert len(sender.sent) == 1
        verify_msg = sender.sent[0]
        assert "Confirm" in verify_msg.subject
        token = verify_msg.text.split("token=")[1].splitlines()[0].strip()

        # Poller sees 0 -> 1 BEFORE confirmation: updates snapshot, sends 0 alerts.
        space_open_1 = {
            "pageNumber": 1,
            "pageSize": 500,
            "total": 1,
            "classSpaces": [
                {
                    "courseId": "MATH 2B",
                    "classSpaceAvailabilities": [
                        {"enrollCode": "29041", "enrolledTotal": 144, "maxEnroll": 145}
                    ],
                }
            ],
        }
        space_full = {
            "pageNumber": 1,
            "pageSize": 500,
            "total": 1,
            "classSpaces": [
                {
                    "courseId": "MATH 2B",
                    "classSpaceAvailabilities": [
                        {"enrollCode": "29041", "enrolledTotal": 145, "maxEnroll": 145}
                    ],
                }
            ],
        }
        space_iter = iter([space_open_1, space_full, space_open_1, space_full, space_open_1])
        ucsb = UCSBApiClient(
            "test-key",
            client=httpx.Client(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, json=next(space_iter)))
            ),
        )
        with psycopg.connect(pg_url) as conn:
            pre_confirm = run_poller_cycle(conn, ucsb, redis_queue, "20271")
            assert pre_confirm.jobs_enqueued == 0
            # Reset to full (145/145).
            reset_stats = run_poller_cycle(conn, ucsb, redis_queue, "20271")
            assert reset_stats.jobs_enqueued == 0

        # 2. Confirm email via one-click link.
        confirm_res = client.get("/watches/confirm", params={"token": token, "format": "json"})
        assert confirm_res.status_code == 200
        assert confirm_res.json()["verified"] is True

        # 3. Seat opens (0 -> 1): Poller pushes to Redis -> Notifier emails once with GOLD + unsub.
        with psycopg.connect(pg_url) as conn:
            open_stats = run_poller_cycle(conn, ucsb, redis_queue, "20271")
            assert open_stats.jobs_enqueued == 1
            assert redis_queue.depths()["queue"] == 1

            notify_stats = run_notifier_once(
                conn,
                redis_queue,
                sender,
                app_base_url="http://127.0.0.1:8000",
                cooldown_minutes=15,
                timeout_seconds=0,
            )
            assert notify_stats is not None
            assert notify_stats.sent == 1
            assert redis_queue.depths() == {"queue": 0, "processing": 0, "dlq": 0}

        assert len(sender.sent) == 2
        alert_msg = sender.sent[1]
        assert "1 seat open in MATH 2B" in alert_msg.subject
        assert "1 seat is open now in MATH 2B" in alert_msg.text
        assert "https://my.sa.ucsb.edu/gold/" in alert_msg.text
        assert "/watches/unsubscribe?token=" in alert_msg.text
        unsub_token = alert_msg.text.split("/watches/unsubscribe?token=")[1].splitlines()[0].strip()

        # 4. Seat flickers 1 -> 0 -> 1 within 15m cooldown: Poller enqueues, Notifier suppresses.
        with psycopg.connect(pg_url) as conn:
            run_poller_cycle(conn, ucsb, redis_queue, "20271")  # 1 -> 0
            flicker = run_poller_cycle(conn, ucsb, redis_queue, "20271")  # 0 -> 1
            assert flicker.jobs_enqueued == 1
            suppressed = run_notifier_once(
                conn,
                redis_queue,
                sender,
                app_base_url="http://127.0.0.1:8000",
                cooldown_minutes=15,
                timeout_seconds=0,
            )
            assert suppressed is not None
            assert suppressed.sent == 0
            assert suppressed.skipped_cooldown == 1
        assert len(sender.sent) == 2

        # 5. Unsubscribe via one-click link -> future openings send nothing.
        unsub_res = client.get(
            "/watches/unsubscribe",
            params={"token": unsub_token, "format": "json"},
        )
        assert unsub_res.status_code == 200
        assert unsub_res.json()["unsubscribed"] is True

        with psycopg.connect(pg_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM watches WHERE active = TRUE")
                assert cur.fetchone()[0] == 0


def test_notifier_retries_only_failed_watchers_and_moves_exhausted_to_dlq(
    pg_url: str,
    redis_queue: RedisAlertQueue,
) -> None:
    _seed_full_math_section(pg_url)
    with psycopg.connect(pg_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (email, email_verified)
                VALUES ('ok@ucsb.edu', TRUE), ('flaky@ucsb.edu', TRUE)
                RETURNING id
                """
            )
            user_ids = [row[0] for row in cur.fetchall()]
            for idx, uid in enumerate(user_ids):
                cur.execute(
                    """
                    INSERT INTO watches (user_id, quarter, enroll_code, active, unsubscribe_token)
                    VALUES (%s, '20271', '29041', TRUE, %s)
                    """,
                    (uid, f"unsub-{idx}"),
                )
        conn.commit()

    detected = datetime.now(UTC) - timedelta(seconds=5)
    job = SeatOpenJob(
        quarter="20271",
        enroll_code="29041",
        course_id="MATH 2B",
        title="CALC W/ ALG & TRIG",
        section_code="0100",
        times="TR 12:30-13:45",
        instructor="PORTER M J",
        previous_open_seats=0,
        new_open_seats=1,
        seat_detected_at=detected,
    )
    redis_queue.enqueue(job)

    flaky_sender = MemoryEmailSender(fail_recipients={"flaky@ucsb.edu"})
    with psycopg.connect(pg_url) as conn:
        attempt1 = run_notifier_once(
            conn,
            redis_queue,
            flaky_sender,
            app_base_url="http://127.0.0.1:8000",
            timeout_seconds=0,
            max_attempts=2,
        )
        assert attempt1 is not None
        assert attempt1.sent == 1
        assert attempt1.failed == 1
        assert redis_queue.depths() == {"queue": 1, "processing": 0, "dlq": 0}

        # Attempt 2 still fails for flaky@ucsb.edu -> must NOT re-send ok@ucsb.edu, moves to DLQ.
        attempt2 = run_notifier_once(
            conn,
            redis_queue,
            flaky_sender,
            app_base_url="http://127.0.0.1:8000",
            timeout_seconds=0,
            max_attempts=2,
        )
        assert attempt2 is not None
        assert attempt2.sent == 0
        assert attempt2.skipped_duplicate == 1
        assert attempt2.failed == 1
        assert redis_queue.depths() == {"queue": 0, "processing": 0, "dlq": 1}

    assert [m.to for m in flaky_sender.sent] == ["ok@ucsb.edu"]

    # Also confirm direct process_alert_job respects cooldown=0 on clean sender.
    clean_sender = MemoryEmailSender()
    with psycopg.connect(pg_url) as conn:
        direct = process_alert_job(
            conn,
            clean_sender,
            job,
            app_base_url="http://127.0.0.1:8000",
            cooldown_minutes=0,
        )
        assert direct.skipped_duplicate == 1
        assert direct.sent == 1
    assert [m.to for m in clean_sender.sent] == ["flaky@ucsb.edu"]


def test_post_watch_without_resend_uses_demo_outbox_message(
    pg_url: str,
    tmp_path: Path,
) -> None:
    _seed_full_math_section(pg_url)
    outbox = tmp_path / "outbox.jsonl"
    app = create_app(Settings(database_url=pg_url, outbox_path=outbox))

    with TestClient(app) as client:
        status_res = client.get("/watches/status")
        assert status_res.status_code == 200
        assert status_res.json() == {"live_email_enabled": False}
        res = client.post(
            "/watches",
            json={"email": "demo@ucsb.edu", "quarter": "20271", "enroll_code": "29041"},
        )
        assert res.status_code == 201
        assert "demo mode" in res.json()["message"].lower()

    assert outbox.exists()
    assert "demo@ucsb.edu" in outbox.read_text(encoding="utf-8")


def _math_2b_sync_payload(*, enrolled_total: int, max_enroll: int = 145) -> dict[str, object]:
    return {
        "pageNumber": 1,
        "pageSize": 500,
        "total": 1,
        "classes": [
            {
                "quarter": "20271",
                "courseId": "MATH      2B ",
                "title": "CALC W/ ALG & TRIG",
                "subjectArea": "MATH    ",
                "objLevelCode": "U",
                "unitsFixed": 5.0,
                "classSections": [
                    {
                        "enrollCode": "29041",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": enrolled_total,
                        "maxEnroll": max_enroll,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {"days": " T R   ", "beginTime": "12:30", "endTime": "13:45"}
                        ],
                        "instructors": [
                            {"instructor": "PORTER M J", "functionCode": "Teaching and in charge"}
                        ],
                    }
                ],
            }
        ],
    }


def _math_2b_space_payload(*, enrolled_total: int, max_enroll: int = 145) -> dict[str, object]:
    return {
        "pageNumber": 1,
        "pageSize": 500,
        "total": 1,
        "classSpaces": [
            {
                "courseId": "MATH 2B",
                "classSpaceAvailabilities": [
                    {
                        "enrollCode": "29041",
                        "enrolledTotal": enrolled_total,
                        "maxEnroll": max_enroll,
                    }
                ],
            }
        ],
    }


def test_catalog_sync_opening_does_not_suppress_poller_alert(
    pg_url: str,
    redis_queue: RedisAlertQueue,
) -> None:
    _seed_full_math_section(pg_url)
    sender = MemoryEmailSender()
    app = create_app(Settings(database_url=pg_url), email_sender=sender)

    with TestClient(app) as client:
        res = client.post(
            "/watches",
            json={"email": "student@ucsb.edu", "quarter": "20271", "enroll_code": "29041"},
        )
        assert res.status_code == 201
        token = sender.sent[0].text.split("token=")[1].splitlines()[0].strip()
        confirm_res = client.get("/watches/confirm", params={"token": token, "format": "json"})
        assert confirm_res.status_code == 200

    ucsb_full_space = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_space_payload(enrolled_total=145))
            )
        ),
    )
    ucsb_open_sync = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_sync_payload(enrolled_total=144))
            )
        ),
    )
    ucsb_open_space = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_space_payload(enrolled_total=144))
            )
        ),
    )

    try:
        with psycopg.connect(pg_url) as conn:
            baseline = run_poller_cycle(conn, ucsb_full_space, redis_queue, "20271")
            assert baseline.jobs_enqueued == 0

            sync_quarter_catalog(conn, ucsb_open_sync, "20271")
            opening = run_poller_cycle(conn, ucsb_open_space, redis_queue, "20271")
            assert opening.jobs_enqueued == 1
            assert redis_queue.depths()["queue"] == 1
    finally:
        ucsb_full_space.close()
        ucsb_open_sync.close()
        ucsb_open_space.close()


def test_catalog_sync_updates_search_open_seats_on_resync(pg_url: str) -> None:
    _seed_full_math_section(pg_url)
    app = create_app(Settings(database_url=pg_url))

    with TestClient(app) as client:
        before = client.get("/sections", params={"quarter": "20271", "course_id": "MATH 2B"})
        assert before.status_code == 200
        assert before.json()["sections"][0]["open_seats"] == 0

    ucsb_open_sync = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_sync_payload(enrolled_total=144))
            )
        ),
    )
    try:
        with psycopg.connect(pg_url) as conn:
            stats = sync_quarter_catalog(conn, ucsb_open_sync, "20271")
            assert stats.snapshots_inserted == 1
    finally:
        ucsb_open_sync.close()

    with TestClient(app) as client:
        after = client.get("/sections", params={"quarter": "20271", "course_id": "MATH 2B"})
        assert after.status_code == 200
        assert after.json()["sections"][0]["open_seats"] == 1


def test_catalog_sync_never_modifies_poller_state(
    pg_url: str,
    redis_queue: RedisAlertQueue,
) -> None:
    _seed_full_math_section(pg_url)

    with psycopg.connect(pg_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM poller_state")
            assert cur.fetchone()[0] == 0

    ucsb_full_space = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_space_payload(enrolled_total=145))
            )
        ),
    )
    ucsb_open_sync = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_sync_payload(enrolled_total=144))
            )
        ),
    )
    try:
        with psycopg.connect(pg_url) as conn:
            run_poller_cycle(conn, ucsb_full_space, redis_queue, "20271")
            sync_quarter_catalog(conn, ucsb_open_sync, "20271")

            with conn.cursor() as cur:
                cur.execute(
                    "SELECT enrolled_total, max_enroll, open_seats FROM poller_state "
                    "WHERE quarter = '20271' AND enroll_code = '29041'"
                )
                assert cur.fetchone() == (145, 145, 0)
    finally:
        ucsb_full_space.close()
        ucsb_open_sync.close()


def test_migration_005_backfills_latest_snapshot_per_section(pg_url: str) -> None:
    older = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    newer = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
    with psycopg.connect(pg_url) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE poller_state")
            cur.execute("DELETE FROM schema_migrations WHERE version = '005_poller_state.sql'")
            cur.execute(
                """
                INSERT INTO space_snapshots (
                    quarter, enroll_code, enrolled_total, max_enroll, open_seats, fetched_at
                ) VALUES
                    ('20271', '29041', 145, 145, 0, %s),
                    ('20271', '29041', 142, 145, 3, %s)
                """,
                (older, newer),
            )
        conn.commit()

    assert apply_migrations(pg_url) == ["005_poller_state.sql"]
    assert apply_migrations(pg_url) == []

    with psycopg.connect(pg_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT enrolled_total, max_enroll, open_seats, checked_at "
                "FROM poller_state WHERE quarter = '20271' AND enroll_code = '29041'"
            )
            assert cur.fetchone() == (142, 145, 3, newer)


def test_unseen_watched_section_open_on_first_poller_cycle_queues_alert(
    pg_url: str,
    redis_queue: RedisAlertQueue,
) -> None:
    _seed_full_math_section(pg_url)
    sender = MemoryEmailSender()
    app = create_app(Settings(database_url=pg_url), email_sender=sender)

    with TestClient(app) as client:
        res = client.post(
            "/watches",
            json={"email": "student@ucsb.edu", "quarter": "20271", "enroll_code": "29041"},
        )
        assert res.status_code == 201
        token = sender.sent[0].text.split("token=")[1].splitlines()[0].strip()
        confirm_res = client.get("/watches/confirm", params={"token": token, "format": "json"})
        assert confirm_res.status_code == 200

    ucsb_open_space = UCSBApiClient(
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_math_2b_space_payload(enrolled_total=144))
            )
        ),
    )
    try:
        with psycopg.connect(pg_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM poller_state")
                assert cur.fetchone()[0] == 0

            first_poll = run_poller_cycle(conn, ucsb_open_space, redis_queue, "20271")
            assert first_poll.jobs_enqueued == 1
            assert redis_queue.depths()["queue"] == 1
    finally:
        ucsb_open_space.close()


def test_build_seat_alert_email_uses_open_now_wording() -> None:
    single = build_seat_alert_email(
        to_email="student@ucsb.edu",
        course_id="MATH 2B",
        title="CALC W/ ALG & TRIG",
        section_code="0100",
        enroll_code="29041",
        times="TR 12:30-13:45",
        instructor="PORTER M J",
        open_seats=1,
        unsubscribe_url="http://127.0.0.1:8000/watches/unsubscribe?token=abc",
    )
    plural = build_seat_alert_email(
        to_email="student@ucsb.edu",
        course_id="MATH 2B",
        title="CALC W/ ALG & TRIG",
        section_code="0100",
        enroll_code="29041",
        times="TR 12:30-13:45",
        instructor="PORTER M J",
        open_seats=3,
        unsubscribe_url="http://127.0.0.1:8000/watches/unsubscribe?token=abc",
    )
    assert "1 seat is open now in MATH 2B" in single.text
    assert "3 seats are open now in MATH 2B" in plural.text
    assert "just opened" not in single.text
    assert "just opened" not in plural.text
