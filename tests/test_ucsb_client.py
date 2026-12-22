"""Unit tests for seatwatch.config and seatwatch.ucsb_client."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from seatwatch.config import ConfigError, load_settings, validate_quarter
from seatwatch.ucsb_client import UCSBApiClient, UCSBApiError


def test_validate_quarter_accepts_valid_codes() -> None:
    assert validate_quarter("20271") == "20271"
    assert validate_quarter(" 20264 ") == "20264"


@pytest.mark.parametrize("bad_quarter", ["", "2027", "20275", "Spring", "2027a"])
def test_validate_quarter_rejects_invalid_codes(bad_quarter: str) -> None:
    with pytest.raises(ConfigError):
        validate_quarter(bad_quarter)


def test_load_settings_rejects_missing_or_placeholder_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("UCSB_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("UCSB_API_KEY=your_ucsb_api_key_here\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="UCSB_API_KEY"):
        load_settings(env_path=env_file)


def test_load_settings_reads_valid_env_and_masks_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("UCSB_API_KEY", raising=False)
    monkeypatch.delenv("UCSB_DEFAULT_QUARTER", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "UCSB_API_KEY=secret-test-key\nUCSB_DEFAULT_QUARTER=20272\n",
        encoding="utf-8",
    )

    settings = load_settings(env_path=env_file)
    assert settings.ucsb_api_key.get_secret_value() == "secret-test-key"
    assert "secret-test-key" not in repr(settings)
    assert settings.ucsb_default_quarter == "20272"


def test_client_sends_auth_header_and_calls_all_three_endpoints() -> None:
    seen_requests: list[tuple[str, dict[str, str], str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (
                str(request.url),
                dict(request.headers),
                request.method,
            )
        )
        if request.url.path.endswith("/v3/classes/search"):
            return httpx.Response(
                200,
                json={"classes": [{"courseId": "MATH 108A", "classSections": []}]},
                headers={"Date": "Fri, 18 Dec 2026 19:30:00 GMT", "X-RateLimit-Remaining": "99"},
            )
        if request.url.path.endswith("/v3/classsection/20271/12345"):
            return httpx.Response(200, json={"enrollCode": "12345"})
        if request.url.path.endswith("/v3/classspaceavailability/20271"):
            return httpx.Response(200, json=[{"enrollCode": "12345", "enrolledTotal": 40}])
        return httpx.Response(404, json={"error": "unexpected path"})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with UCSBApiClient("test-key-123", client=http_client) as api:
        search = api.search_classes("20271", subject_code="math", page_number=2, page_size=5)
        section = api.get_class_section("20271", "12345")
        space = api.get_space_availability("20271")

    assert search.status_code == 200
    assert search.headers["x-ratelimit-remaining"] == "99"
    assert "ucsb-api-key" not in search.headers
    assert section.payload == {"enrollCode": "12345"}
    assert space.payload == [{"enrollCode": "12345", "enrolledTotal": 40}]

    assert len(seen_requests) == 3
    for _, headers, method in seen_requests:
        assert method == "GET"
        assert headers["ucsb-api-key"] == "test-key-123"
        assert headers["accept"] == "application/json"

    assert "quarter=20271" in seen_requests[0][0]
    assert "subjectCode=MATH" in seen_requests[0][0]
    assert "pageNumber=2" in seen_requests[0][0]
    assert "pageSize=5" in seen_requests[0][0]


def test_client_raises_ucsb_api_error_on_http_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text=json.dumps({"message": "Rate limit exceeded"}))

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = UCSBApiClient("test-key-123", client=http_client)

    with pytest.raises(UCSBApiError) as exc_info:
        client.get_space_availability("20271")

    assert exc_info.value.status_code == 429
    assert "/v3/classspaceavailability/20271" in exc_info.value.endpoint


def test_fetch_all_space_availability_paginates_when_server_caps_page_size() -> None:
    seen_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("pageNumber", "1")
        seen_pages.append(f"{page}:{request.url.params.get('pageSize')}")
        if page == "1":
            return httpx.Response(
                200,
                json={
                    "pageNumber": 1,
                    "pageSize": 2,
                    "total": 3,
                    "classSpaces": [
                        {"courseId": "MATH 2B", "classSpaceAvailabilities": []},
                        {"courseId": "MATH 3A", "classSpaceAvailabilities": []},
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "pageNumber": 2,
                "pageSize": 2,
                "total": 3,
                "classSpaces": [
                    {"courseId": "MATH 8", "classSpaceAvailabilities": []},
                ],
            },
        )

    client = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    snapshot = client.fetch_all_space_availability("20271", page_size=500)

    assert seen_pages == ["1:500", "2:500"]
    assert len(snapshot.responses) == 2
    assert snapshot.requested_page_size == 500
    assert snapshot.reported_page_size == 2
    assert snapshot.reported_total == 3
    assert [c["courseId"] for c in snapshot.class_spaces] == ["MATH 2B", "MATH 3A", "MATH 8"]


def test_fetch_all_space_availability_rejects_unexpected_shape() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": []})

    client = UCSBApiClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(UCSBApiError, match="classSpaces"):
        client.fetch_all_space_availability("20271")
