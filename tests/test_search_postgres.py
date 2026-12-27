"""PostgreSQL integration tests for migrations, catalog sync, and GET /sections."""

from __future__ import annotations

import os
from collections.abc import Iterator
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from seatwatch.api import create_app
from seatwatch.catalog_sync import sync_quarter_catalog
from seatwatch.config import Settings
from seatwatch.db import apply_migrations
from seatwatch.ucsb_client import UCSBApiClient

DEFAULT_DEV_DB_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://seatwatch:seatwatch@localhost:5432/seatwatch",
)


def _derive_test_db_url(base_url: str) -> tuple[str, str]:
    """Return (admin_db_url, test_db_url) targeting a dedicated seatwatch_test database."""
    explicit = os.getenv("TEST_DATABASE_URL")
    if explicit:
        parsed = urlparse(explicit)
        return base_url, explicit if parsed.path else f"{explicit}/seatwatch_test"
    parsed = urlparse(base_url)
    test_path = "/seatwatch_test"
    test_url = urlunparse(parsed._replace(path=test_path))
    return base_url, test_url


@pytest.fixture
def pg_url() -> Iterator[str]:
    """Verify Postgres is reachable and isolate test data in a dedicated test database."""
    admin_url, test_url = _derive_test_db_url(DEFAULT_DEV_DB_URL)
    test_db_name = urlparse(test_url).path.lstrip("/") or "seatwatch_test"
    try:
        with psycopg.connect(admin_url, connect_timeout=2, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM pg_database WHERE datname = %s",
                    (test_db_name,),
                )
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


def _sample_ucsb_catalog() -> dict[str, object]:
    return {
        "pageNumber": 1,
        "pageSize": 500,
        "total": 3,
        "classes": [
            {
                "quarter": "20271",
                "courseId": "MATH      2B ",
                "title": "CALC W/ ALG & TRIG",
                "subjectArea": "MATH    ",
                "objLevelCode": "U",
                "unitsFixed": 5.0,
                "generalEducation": [{"geCode": "C"}, {"geCode": "QNT"}],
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
            },
            {
                "quarter": "20271",
                "courseId": "MATH    108A ",
                "title": "INTRO LINEAR ALGEBRA",
                "subjectArea": "MATH    ",
                "objLevelCode": "U",
                "unitsFixed": 4.0,
                "classSections": [
                    {
                        "enrollCode": "30112",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": 28,
                        "maxEnroll": 35,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {"days": "M W    ", "beginTime": "11:00", "endTime": "12:15"}
                        ],
                        "instructors": [
                            {"instructor": "NGUYEN G", "functionCode": "Teaching and in charge"}
                        ],
                    },
                    {
                        "enrollCode": "30113",
                        "section": "0101",
                        "typeInstruction": "DIS",
                        "enrolledTotal": 20,
                        "maxEnroll": 25,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {"days": "    F  ", "beginTime": "09:00", "endTime": "09:50"}
                        ],
                        "instructors": [
                            {"instructor": "TA LEE", "functionCode": "Teaching but not in charge"}
                        ],
                    },
                ],
            },
            {
                "quarter": "20271",
                "courseId": "ANTH    135  ",
                "title": "CULT ANTH OF MEXICO",
                "subjectArea": "ANTH    ",
                "objLevelCode": "U",
                "unitsFixed": 4.0,
                "generalEducation": [
                    {"geCode": "D"},
                    {"geCode": "NWC"},
                    {"geCode": "WRT"},
                ],
                "classSections": [
                    {
                        "enrollCode": "00455",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": None,
                        "maxEnroll": 40,
                        "classClosed": "Y",
                        "courseCancelled": None,
                        "timeLocations": [
                            {"days": "M W    ", "beginTime": "12:30", "endTime": "13:45"}
                        ],
                        "instructors": [
                            {"instructor": "PACHECO R", "functionCode": "Teaching and in charge"}
                        ],
                    }
                ],
            },
        ],
    }


def test_migrations_and_catalog_sync_are_idempotent(pg_url: str) -> None:
    assert apply_migrations(pg_url) == []

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_sample_ucsb_catalog())

    api = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with psycopg.connect(pg_url) as conn:
        first_stats = sync_quarter_catalog(conn, api, "20271")
        second_stats = sync_quarter_catalog(conn, api, "20271")

    assert first_stats.sections_upserted == 4
    assert first_stats.snapshots_inserted == 4
    assert second_stats.sections_upserted == 4
    assert second_stats.snapshots_inserted == 0


def test_get_sections_filters_and_closed_section_guard(pg_url: str) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_sample_ucsb_catalog())

    api = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with psycopg.connect(pg_url) as conn:
        sync_quarter_catalog(conn, api, "20271")

    app = create_app(Settings(database_url=pg_url))
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/quarters").json() == {"quarters": ["20271"]}
        assert client.get("/departments", params={"quarter": "20271"}).json() == {
            "quarter": "20271",
            "departments": ["ANTH", "MATH"],
        }

        # Upper-div math, no Fridays, after 10:00 -> only MATH 108A 0100 matches.
        res = client.get(
            "/sections",
            params={
                "quarter": "20271",
                "dept": "math",
                "level": "upper",
                "exclude_days": "F",
                "start_after": "10:00",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 1
        assert len(body["sections"]) == 1
        sec = body["sections"][0]
        assert sec["enroll_code"] == "30112"
        assert sec["open_seats"] == 7
        assert sec["instructor"] == "NGUYEN G"

        # Closed section ANTH 135 (enrolledTotal=None, classClosed='Y') must not show as open.
        open_res = client.get("/sections", params={"quarter": "20271", "only_open": True})
        codes = {item["enroll_code"] for item in open_res.json()["sections"]}
        assert "00455" not in codes
        assert "29041" not in codes
        assert codes == {"30112", "30113"}

        # Keyword search matches title/course/enroll code.
        q_res = client.get("/sections", params={"quarter": "20271", "q": "PORTER"})
        assert [s["enroll_code"] for s in q_res.json()["sections"]] == ["29041"]

        # Invalid quarter or day fails cleanly with 422.
        assert client.get("/sections", params={"quarter": "bad"}).status_code == 422
        bad_day = client.get("/sections", params={"quarter": "20271", "exclude_days": "X"})
        assert bad_day.status_code == 422
        bad_ge = client.get("/sections", params={"quarter": "20271", "ge": "bad!"})
        assert bad_ge.status_code == 422

        # GE codes endpoint and filtering (single, multi, and ANY).
        ge_res = client.get("/ge-codes", params={"quarter": "20271"})
        assert ge_res.status_code == 200
        assert ge_res.json()["ge_codes"] == [
            {"code": "C", "course_count": 1},
            {"code": "D", "course_count": 1},
            {"code": "NWC", "course_count": 1},
            {"code": "QNT", "course_count": 1},
            {"code": "WRT", "course_count": 1},
        ]

        d_wrt = client.get("/sections", params={"quarter": "20271", "ge": ["D", "WRT"]})
        assert [s["course_id"] for s in d_wrt.json()["sections"]] == ["ANTH 135"]

        any_ge = client.get("/sections", params={"quarter": "20271", "ge": "ANY"})
        assert {s["course_id"] for s in any_ge.json()["sections"]} == {"ANTH 135", "MATH 2B"}

        # Course directory aggregation and exact course_id filtering.
        courses_res = client.get("/courses", params={"quarter": "20271"})
        assert courses_res.status_code == 200
        courses_body = courses_res.json()
        assert courses_body["total"] == 3
        by_course = {c["course_id"]: c for c in courses_body["courses"]}
        assert by_course["MATH 108A"]["section_count"] == 2
        assert by_course["MATH 108A"]["open_sections"] == 2
        assert by_course["ANTH 135"]["open_sections"] == 0
        assert by_course["MATH 2B"]["ge_codes"] == ["C", "QNT"]

        exact_course = client.get(
            "/sections",
            params={"quarter": "20271", "course_id": "MATH 2B"},
        )
        assert [s["enroll_code"] for s in exact_course.json()["sections"]] == ["29041"]


def test_delivery_mode_filtering_and_course_aggregation(pg_url: str) -> None:
    payload: dict[str, object] = {
        "pageNumber": 1,
        "pageSize": 500,
        "total": 4,
        "classes": [
            {
                "quarter": "20271",
                "courseId": "CMPSC   130A ",
                "title": "DATA STRUCT ALGOR",
                "subjectArea": "CMPSC   ",
                "objLevelCode": "U",
                "unitsFixed": 4.0,
                "onLineCourse": False,
                "classSections": [
                    {
                        "enrollCode": "41001",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": 50,
                        "maxEnroll": 80,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {
                                "days": "M W    ",
                                "beginTime": "11:00",
                                "endTime": "12:15",
                                "building": "WEBB",
                                "room": "1100",
                            }
                        ],
                        "instructors": [
                            {"instructor": "SURI S", "functionCode": "Teaching and in charge"}
                        ],
                    }
                ],
            },
            {
                "quarter": "20271",
                "courseId": "WRIT     2E  ",
                "title": "ACAD WRITING ONLINE",
                "subjectArea": "WRIT    ",
                "objLevelCode": "L",
                "unitsFixed": 4.0,
                "onLineCourse": True,
                "classSections": [
                    {
                        "enrollCode": "42001",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": 18,
                        "maxEnroll": 24,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {
                                "days": None,
                                "beginTime": None,
                                "endTime": None,
                                "building": "ON",
                                "room": "ASYNC",
                            }
                        ],
                        "instructors": [
                            {"instructor": "STAFF", "functionCode": "Teaching and in charge"}
                        ],
                    }
                ],
            },
            {
                "quarter": "20271",
                "courseId": "CHIN      2  ",
                "title": "ELEM CHINESE",
                "subjectArea": "CHIN    ",
                "objLevelCode": "L",
                "unitsFixed": 5.0,
                "onLineCourse": False,
                "classSections": [
                    {
                        "enrollCode": "43001",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": 12,
                        "maxEnroll": 20,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {
                                "days": "M W    ",
                                "beginTime": "09:00",
                                "endTime": "09:50",
                                "building": "HSSB",
                                "room": "2251",
                            },
                            {
                                "days": None,
                                "beginTime": None,
                                "endTime": None,
                                "building": "ON",
                                "room": "ASYNC",
                            },
                        ],
                        "instructors": [
                            {"instructor": "CHEN L", "functionCode": "Teaching and in charge"}
                        ],
                    }
                ],
            },
            {
                "quarter": "20271",
                "courseId": "GEOG   W 176A",
                "title": "GEOGRAPHIC INFO SYS",
                "subjectArea": "GEOG    ",
                "objLevelCode": "U",
                "unitsFixed": 5.0,
                "onLineCourse": True,
                "classSections": [
                    {
                        "enrollCode": "44001",
                        "section": "0100",
                        "typeInstruction": "LEC",
                        "enrolledTotal": 60,
                        "maxEnroll": 75,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {
                                "days": None,
                                "beginTime": None,
                                "endTime": None,
                                "building": "ON",
                                "room": "ASYNC",
                            }
                        ],
                        "instructors": [
                            {"instructor": "JANOWICZ K", "functionCode": "Teaching and in charge"}
                        ],
                    },
                    {
                        "enrollCode": "44002",
                        "section": "0101",
                        "typeInstruction": "LAB",
                        "enrolledTotal": 20,
                        "maxEnroll": 25,
                        "classClosed": None,
                        "courseCancelled": None,
                        "timeLocations": [
                            {
                                "days": "  T    ",
                                "beginTime": "14:00",
                                "endTime": "15:50",
                                "building": "ELLSN",
                                "room": "2616",
                            }
                        ],
                        "instructors": [
                            {"instructor": "TA KIM", "functionCode": "Teaching but not in charge"}
                        ],
                    },
                ],
            },
        ],
    }

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=payload))
    http_client = httpx.Client(transport=transport, base_url="https://api.ucsb.edu")
    ucsb_client = UCSBApiClient("test-key", client=http_client)
    try:
        with psycopg.connect(pg_url) as conn:
            stats = sync_quarter_catalog(conn, ucsb_client, "20271")
            assert stats.sections_upserted == 5
    finally:
        ucsb_client.close()
        http_client.close()

    with TestClient(create_app(Settings(database_url=SecretStr(pg_url)))) as client:
        in_person_sections = client.get(
            "/sections",
            params={"quarter": "20271", "delivery_mode": "in_person"},
        )
        assert in_person_sections.status_code == 200
        assert [s["enroll_code"] for s in in_person_sections.json()["sections"]] == ["41001"]
        assert in_person_sections.json()["sections"][0]["delivery_mode"] == "in_person"

        online_sections = client.get(
            "/sections",
            params={"quarter": "20271", "delivery_mode": "online"},
        )
        assert online_sections.status_code == 200
        online_rows = online_sections.json()["sections"]
        assert sorted(s["enroll_code"] for s in online_rows) == ["42001", "44001"]
        assert any(s["times"] == "Online (Async)" for s in online_rows)

        hybrid_sections = client.get(
            "/sections",
            params={"quarter": "20271", "delivery_mode": "hybrid"},
        )
        assert hybrid_sections.status_code == 200
        assert sorted(s["enroll_code"] for s in hybrid_sections.json()["sections"]) == [
            "43001",
            "44002",
        ]

        online_courses = client.get(
            "/courses",
            params={"quarter": "20271", "delivery_mode": "online"},
        )
        assert online_courses.status_code == 200
        assert [c["course_id"] for c in online_courses.json()["courses"]] == ["WRIT 2E"]

        hybrid_courses = client.get(
            "/courses",
            params={"quarter": "20271", "delivery_mode": "hybrid"},
        )
        assert hybrid_courses.status_code == 200
        assert sorted(c["course_id"] for c in hybrid_courses.json()["courses"]) == [
            "CHIN 2",
            "GEOG W 176A",
        ]

        assert (
            client.get(
                "/sections",
                params={"quarter": "20271", "delivery_mode": "async"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/courses",
                params={"quarter": "20271", "delivery_mode": "async"},
            ).status_code
            == 422
        )
