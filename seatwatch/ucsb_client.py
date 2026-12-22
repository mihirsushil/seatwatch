"""Thin HTTP client wrapper for the UCSB Academic Curriculums v3 API."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from seatwatch.config import DEFAULT_UCSB_BASE_URL, validate_quarter

DIAGNOSTIC_HEADER_NAMES = frozenset(
    {
        "date",
        "cache-control",
        "etag",
        "last-modified",
        "retry-after",
        "content-type",
        "x-cache",
        "age",
    }
)


class UCSBApiError(RuntimeError):
    """Raised when a UCSB API request fails or returns an error status."""

    def __init__(
        self,
        message: str,
        *,
        endpoint: str,
        status_code: int | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.endpoint = endpoint
        self.status_code = status_code
        self.response_body = response_body


@dataclass(frozen=True)
class ApiResponse:
    """Captured response payload alongside latency and HTTP metadata."""

    endpoint: str
    status_code: int
    fetched_at: datetime
    elapsed_ms: float
    headers: dict[str, str]
    payload: Any


@dataclass(frozen=True)
class SpaceAvailabilityPages:
    """Aggregated paginated response from /v3/classspaceavailability/{quarter}."""

    responses: list[ApiResponse]
    class_spaces: list[dict[str, Any]]
    requested_page_size: int
    reported_page_size: int | None
    reported_total: int | None


@dataclass(frozen=True)
class ClassesPages:
    """Aggregated paginated response from /v3/classes/search."""

    responses: list[ApiResponse]
    classes: list[dict[str, Any]]
    requested_page_size: int
    reported_page_size: int | None
    reported_total: int | None


def _extract_diagnostic_headers(headers: httpx.Headers) -> dict[str, str]:
    """Keep only cache, timing, and rate-limit headers; never store auth headers."""
    selected: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if lowered in DIAGNOSTIC_HEADER_NAMES or lowered.startswith("x-ratelimit"):
            selected[lowered] = value
    return selected


def _validate_enroll_code(enroll_code: str) -> str:
    """Validate and normalize a 5-character UCSB enroll code."""
    cleaned = enroll_code.strip()
    if not cleaned:
        raise ValueError("enroll_code must be a non-empty string.")
    return cleaned


class UCSBApiClient:
    """Client for the three Academic Curriculums v3 endpoints used by SeatWatch."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_UCSB_BASE_URL,
        timeout_seconds: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("api_key must not be empty.")

        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=self._base_url,
            timeout=timeout_seconds,
            headers={
                "ucsb-api-key": cleaned_key,
                "Accept": "application/json",
            },
        )
        # Ensure injected test clients still receive the base URL and auth headers.
        if client is not None:
            if not str(self._client.base_url):
                self._client.base_url = self._base_url
            self._client.headers["ucsb-api-key"] = cleaned_key
            self._client.headers["Accept"] = "application/json"

    def __enter__(self) -> UCSBApiClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying httpx client if created by this instance."""
        if self._owns_client:
            self._client.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> ApiResponse:
        """Send a GET request, measure latency, and return parsed JSON with metadata."""
        started = time.perf_counter()
        try:
            response = self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise UCSBApiError(
                f"Network error calling {path}: {exc}",
                endpoint=path,
            ) from exc

        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        fetched_at = datetime.now(UTC)
        diag_headers = _extract_diagnostic_headers(response.headers)

        if response.status_code >= 400:
            body_preview = response.text[:500]
            raise UCSBApiError(
                f"UCSB API returned HTTP {response.status_code} for {path}: {body_preview}",
                endpoint=path,
                status_code=response.status_code,
                response_body=body_preview,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise UCSBApiError(
                f"UCSB API returned non-JSON body for {path}",
                endpoint=path,
                status_code=response.status_code,
                response_body=response.text[:500],
            ) from exc

        return ApiResponse(
            endpoint=path,
            status_code=response.status_code,
            fetched_at=fetched_at,
            elapsed_ms=elapsed_ms,
            headers=diag_headers,
            payload=payload,
        )

    def search_classes(
        self,
        quarter: str,
        *,
        subject_code: str | None = None,
        page_number: int = 1,
        page_size: int = 10,
        **extra_params: Any,
    ) -> ApiResponse:
        """Query GET /v3/classes/search for courses and sections in a quarter."""
        validated_quarter = validate_quarter(quarter)
        params: dict[str, Any] = {
            "quarter": validated_quarter,
            "pageNumber": page_number,
            "pageSize": page_size,
        }
        if subject_code is not None and subject_code.strip():
            params["subjectCode"] = subject_code.strip().upper()
        for key, value in extra_params.items():
            if value is not None:
                params[key] = value
        return self._get("/v3/classes/search", params=params)

    def get_class_section(self, quarter: str, enroll_code: str) -> ApiResponse:
        """Query GET /v3/classsection/{quarter}/{enrollcode} for one section."""
        validated_quarter = validate_quarter(quarter)
        cleaned_code = _validate_enroll_code(enroll_code)
        return self._get(f"/v3/classsection/{validated_quarter}/{cleaned_code}")

    def get_space_availability(
        self,
        quarter: str,
        *,
        enroll_code: str | None = None,
        page_number: int | None = None,
        page_size: int | None = None,
    ) -> ApiResponse:
        """Query GET /v3/classspaceavailability/{quarter} for one or a page of courses."""
        validated_quarter = validate_quarter(quarter)
        params: dict[str, Any] = {}
        if enroll_code is not None:
            params["enrollCode"] = _validate_enroll_code(enroll_code)
        if page_number is not None:
            if page_number < 1:
                raise ValueError("page_number must be >= 1.")
            params["pageNumber"] = page_number
        if page_size is not None:
            if page_size < 1:
                raise ValueError("page_size must be >= 1.")
            params["pageSize"] = page_size
        return self._get(
            f"/v3/classspaceavailability/{validated_quarter}",
            params=params or None,
        )

    def _fetch_all_pages(
        self,
        fetch_page: Callable[[int], ApiResponse],
        *,
        items_key: str,
        page_size: int,
    ) -> tuple[list[ApiResponse], list[dict[str, Any]], int | None, int | None]:
        """Iterate paginated UCSB endpoints until all reported items are fetched."""
        if page_size < 1:
            raise ValueError("page_size must be >= 1.")

        responses: list[ApiResponse] = []
        items: list[dict[str, Any]] = []
        reported_page_size: int | None = None
        reported_total: int | None = None
        page_number = 1

        while True:
            response = fetch_page(page_number)
            responses.append(response)
            payload = response.payload

            if isinstance(payload, list):
                items.extend(item for item in payload if isinstance(item, dict))
                reported_total = len(items)
                break

            if not isinstance(payload, dict) or not isinstance(payload.get(items_key), list):
                raise UCSBApiError(
                    f"Unexpected payload shape from {response.endpoint}: "
                    f"expected dict with list '{items_key}'.",
                    endpoint=response.endpoint,
                    status_code=response.status_code,
                )

            page_items = [item for item in payload[items_key] if isinstance(item, dict)]
            items.extend(page_items)

            if isinstance(payload.get("pageSize"), int):
                reported_page_size = payload["pageSize"]
            if isinstance(payload.get("total"), int):
                reported_total = payload["total"]

            effective_page_size = reported_page_size or len(page_items)
            if not page_items or reported_total is None:
                break
            # Use page_number * effective_page_size so server-side omissions (e.g. 499/500)
            # do not stop pagination prematurely on intermediate pages.
            if page_number * effective_page_size >= reported_total:
                break
            page_number += 1

        return responses, items, reported_page_size, reported_total

    def fetch_all_classes(
        self,
        quarter: str,
        *,
        subject_code: str | None = None,
        page_size: int = 500,
    ) -> ClassesPages:
        """Fetch all pages of /v3/classes/search for a quarter (and optional subject)."""
        responses, classes, reported_page_size, reported_total = self._fetch_all_pages(
            lambda page: self.search_classes(
                quarter,
                subject_code=subject_code,
                page_number=page,
                page_size=page_size,
            ),
            items_key="classes",
            page_size=page_size,
        )
        return ClassesPages(
            responses=responses,
            classes=classes,
            requested_page_size=page_size,
            reported_page_size=reported_page_size,
            reported_total=reported_total,
        )

    def fetch_all_space_availability(
        self,
        quarter: str,
        *,
        page_size: int = 100,
    ) -> SpaceAvailabilityPages:
        """Fetch all pages of /v3/classspaceavailability/{quarter} for one quarter."""
        responses, class_spaces, reported_page_size, reported_total = self._fetch_all_pages(
            lambda page: self.get_space_availability(
                quarter,
                page_number=page,
                page_size=page_size,
            ),
            items_key="classSpaces",
            page_size=page_size,
        )
        return SpaceAvailabilityPages(
            responses=responses,
            class_spaces=class_spaces,
            requested_page_size=page_size,
            reported_page_size=reported_page_size,
            reported_total=reported_total,
        )
