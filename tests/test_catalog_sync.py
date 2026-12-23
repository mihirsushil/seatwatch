"""Unit tests for UCSB catalog normalization and class pagination."""

from __future__ import annotations

from datetime import UTC, datetime, time

import httpx

from seatwatch.catalog_sync import (
    classify_delivery_mode,
    compute_open_seats,
    extract_primary_instructor,
    normalize_classes_payload,
    normalize_schedule,
    parse_course_parts,
)
from seatwatch.ucsb_client import UCSBApiClient


def test_parse_course_parts_handles_padding_multiword_depts_and_levels() -> None:
    assert parse_course_parts("MATH      2B ", "MATH    ", "U") == (
        "MATH 2B",
        "MATH",
        "2B",
        2,
        "lower",
    )
    assert parse_course_parts("MATH    108A ", "MATH    ", "U") == (
        "MATH 108A",
        "MATH",
        "108A",
        108,
        "upper",
    )
    assert parse_course_parts("C LIT   101", "C LIT   ", "U") == (
        "C LIT 101",
        "C LIT",
        "101",
        101,
        "upper",
    )
    assert parse_course_parts("CMPSC   291A", "CMPSC   ", "G") == (
        "CMPSC 291A",
        "CMPSC",
        "291A",
        291,
        "grad",
    )


def test_normalize_schedule_and_instructor() -> None:
    days, begin, end, text = normalize_schedule(
        [
            {"days": " T R   ", "beginTime": "12:30", "endTime": "13:45"},
            {"days": "  F    ", "beginTime": "14:00", "endTime": "14:50"},
        ]
    )
    assert days == "TRF"
    assert begin == time(12, 30)
    assert end == time(14, 50)
    assert text == "TR 12:30-13:45; F 14:00-14:50"

    assert normalize_schedule([]) == ("", None, None, "TBA")
    assert normalize_schedule([{"building": "ON", "room": "ASYNC"}]) == (
        "",
        None,
        None,
        "Online (Async)",
    )
    assert extract_primary_instructor(
        [
            {"instructor": "TA ONE", "functionCode": "Teaching but not in charge"},
            {"instructor": "PORTER M J", "functionCode": "Teaching and in charge"},
        ]
    ) == "PORTER M J"
    assert extract_primary_instructor([]) == "TBA"


def test_compute_open_seats_handles_null_closed_and_overenrolled() -> None:
    assert (
        compute_open_seats(
            enrolled_total=None,
            max_enroll=35,
            class_closed=False,
            course_cancelled=False,
        )
        == 35
    )
    assert (
        compute_open_seats(
            enrolled_total=None,
            max_enroll=40,
            class_closed=True,
            course_cancelled=False,
        )
        == 0
    )
    assert (
        compute_open_seats(
            enrolled_total=10,
            max_enroll=25,
            class_closed=False,
            course_cancelled=True,
        )
        == 0
    )
    assert (
        compute_open_seats(
            enrolled_total=19,
            max_enroll=18,
            class_closed=False,
            course_cancelled=False,
        )
        == 0
    )


def test_classify_delivery_mode_handles_in_person_online_and_hybrid() -> None:
    assert classify_delivery_mode([{"building": "WEBB", "room": "1100"}], online_course=False) == (
        "in_person"
    )
    assert classify_delivery_mode([{"building": "ON", "room": "ASYNC"}], online_course=True) == (
        "online"
    )
    assert classify_delivery_mode([{"building": "ON", "room": "LINE"}], online_course=False) == (
        "online"
    )
    assert (
        classify_delivery_mode(
            [{"building": "HSSB", "room": "2251"}, {"building": "ON", "room": "ASYNC"}],
            online_course=False,
        )
        == "hybrid"
    )
    assert classify_delivery_mode([{"building": "BUCHN", "room": "1930"}], online_course=True) == (
        "hybrid"
    )


def test_fetch_all_classes_continues_when_page_returns_fewer_than_page_size() -> None:
    seen_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("pageNumber", "1")
        seen_pages.append(page)
        if page == "1":
            return httpx.Response(
                200,
                json={"pageNumber": 1, "pageSize": 2, "total": 3, "classes": [{"courseId": "A 1"}]},
            )
        return httpx.Response(
            200,
            json={"pageNumber": 2, "pageSize": 2, "total": 3, "classes": [{"courseId": "A 2"}]},
        )

    client = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    pages = client.fetch_all_classes("20271", page_size=2)
    assert seen_pages == ["1", "2"]
    assert len(pages.classes) == 2


def test_normalize_classes_payload_deduplicates_sections() -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    courses = [
        {
            "quarter": "20271",
            "courseId": "MATH    108A ",
            "title": "LINEAR ALGEBRA",
            "subjectArea": "MATH    ",
            "objLevelCode": "U",
            "unitsFixed": 4.0,
            "generalEducation": [{"geCode": "QNT"}],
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
                        {"days": "M W F  ", "beginTime": "11:00", "endTime": "11:50"}
                    ],
                    "instructors": [
                        {"instructor": "NGUYEN G", "functionCode": "Teaching and in charge"}
                    ],
                },
                {
                    "enrollCode": "30112",
                    "section": "0100",
                    "typeInstruction": "LEC",
                    "enrolledTotal": 29,
                    "maxEnroll": 35,
                    "classClosed": None,
                    "courseCancelled": None,
                    "timeLocations": [
                        {"days": "M W F  ", "beginTime": "11:00", "endTime": "11:50"}
                    ],
                    "instructors": [
                        {"instructor": "NGUYEN G", "functionCode": "Teaching and in charge"}
                    ],
                },
            ],
        }
    ]
    sections = normalize_classes_payload(courses, default_quarter="20271", fetched_at=now)
    assert len(sections) == 1
    assert sections[0].open_seats == 6
    assert sections[0].level == "upper"
    assert sections[0].days == "MWF"
