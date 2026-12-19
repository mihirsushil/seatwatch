"""Tests for the Week 1 probe script helpers and workflows."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from scripts.probe_ucsb import (
    count_records,
    count_sections,
    extract_first_enroll_code,
    payload_digest,
    run_poll,
    run_smoke,
)
from seatwatch.ucsb_client import UCSBApiClient


def test_extract_first_enroll_code_handles_nested_sections() -> None:
    payload = {
        "classes": [
            {"courseId": "MATH 108A", "classSections": [{"enrollCode": "30112"}]},
        ]
    }
    assert extract_first_enroll_code(payload) == "30112"
    assert extract_first_enroll_code({"classes": []}) is None


def test_payload_digest_ignores_dict_key_order() -> None:
    a = [{"enrollCode": "30112", "enrolledTotal": 25}]
    b = [{"enrolledTotal": 25, "enrollCode": "30112"}]
    assert payload_digest(a) == payload_digest(b)


def test_run_smoke_saves_raw_responses(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v3/classes/search"):
            return httpx.Response(
                200,
                json={"classes": [{"classSections": [{"enrollCode": "30112"}]}]},
            )
        if request.url.path.endswith("/v3/classsection/20271/30112"):
            return httpx.Response(200, json={"enrollCode": "30112", "title": "LINEAR ALGEBRA"})
        if request.url.path.endswith("/v3/classspaceavailability/20271"):
            return httpx.Response(200, json=[{"enrollCode": "30112", "enrolledTotal": 30}])
        return httpx.Response(404)

    api = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out_file = run_smoke(
        api,
        quarter="20271",
        subject="MATH",
        enroll_code=None,
        output_dir=tmp_path,
    )

    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["enroll_code"] == "30112"
    assert saved["class_section"]["payload"]["title"] == "LINEAR ALGEBRA"
    assert saved["class_space_availability"]["payload"][0]["enrolledTotal"] == 30


def test_count_records_and_sections_handles_class_spaces() -> None:
    payload = {
        "pageNumber": 1,
        "pageSize": 10,
        "total": 1,
        "classSpaces": [
            {
                "courseId": "MATH 2B",
                "classSpaceAvailabilities": [
                    {"enrollCode": "29041", "enrolledTotal": 145, "maxEnroll": 145},
                    {"enrollCode": "29058", "enrolledTotal": 24, "maxEnroll": 24},
                ],
            }
        ],
    }
    assert count_records(payload) == 1
    assert count_sections(payload["classSpaces"]) == 2


def test_run_poll_writes_timestamped_jsonl_snapshots(tmp_path: Path) -> None:
    responses = iter(
        [
            {
                "pageNumber": 1,
                "pageSize": 100,
                "total": 2,
                "classSpaces": [
                    {
                        "courseId": "MATH 2B",
                        "classSpaceAvailabilities": [
                            {"enrollCode": "29041", "enrolledTotal": 145, "maxEnroll": 145}
                        ],
                    }
                ],
            },
            {
                "pageNumber": 2,
                "pageSize": 100,
                "total": 2,
                "classSpaces": [
                    {
                        "courseId": "MATH 8",
                        "classSpaceAvailabilities": [
                            {"enrollCode": "30112", "enrolledTotal": 30, "maxEnroll": 30}
                        ],
                    }
                ],
            },
            {
                "pageNumber": 1,
                "pageSize": 100,
                "total": 2,
                "classSpaces": [
                    {
                        "courseId": "MATH 2B",
                        "classSpaceAvailabilities": [
                            {"enrollCode": "29041", "enrolledTotal": 144, "maxEnroll": 145}
                        ],
                    },
                    {
                        "courseId": "MATH 8",
                        "classSpaceAvailabilities": [
                            {"enrollCode": "30112", "enrolledTotal": 30, "maxEnroll": 30}
                        ],
                    },
                ],
            },
        ]
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    api = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    sleeps: list[float] = []
    log_path = run_poll(
        api,
        quarter="20271",
        interval_seconds=120.0,
        cycles=2,
        page_size=100,
        output_dir=tmp_path,
        sleep_fn=sleeps.append,
    )

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first["pages_fetched"] == 2
    assert first["course_count"] == 2
    assert first["section_count"] == 2
    assert first["reported_total"] == 2
    assert second["pages_fetched"] == 1
    assert first["payload_sha256"] != second["payload_sha256"]
    assert sleeps == [120.0]
