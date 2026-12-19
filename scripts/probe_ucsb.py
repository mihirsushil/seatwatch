"""Week 1 probe script to smoke-test UCSB API endpoints and log space snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from seatwatch.config import ConfigError, load_settings
from seatwatch.ucsb_client import (
    ApiResponse,
    SpaceAvailabilityPages,
    UCSBApiClient,
    UCSBApiError,
)

DEFAULT_DATA_DIR = Path("data")


def extract_first_enroll_code(search_payload: Any) -> str | None:
    """Find the first non-empty enrollCode inside a /v3/classes/search payload."""
    classes = search_payload.get("classes") if isinstance(search_payload, dict) else search_payload
    if not isinstance(classes, list):
        return None

    for course in classes:
        if not isinstance(course, dict):
            continue
        direct_code = course.get("enrollCode")
        if isinstance(direct_code, str) and direct_code.strip():
            return direct_code.strip()

        sections = course.get("classSections")
        if not isinstance(sections, list):
            continue
        for section in sections:
            if isinstance(section, dict):
                code = section.get("enrollCode")
                if isinstance(code, str) and code.strip():
                    return code.strip()
    return None


def payload_digest(payload: Any) -> str:
    """Return a stable SHA-256 hex digest of a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def count_records(payload: Any) -> int | None:
    """Count primary records in a list or standard UCSB wrapper dict."""
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("classes", "classSpaces", "classSpaceAvailability", "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return len(value)
    return None


def count_sections(class_spaces: list[dict[str, Any]]) -> int:
    """Count section entries nested under classSpaces course records."""
    total = 0
    for course in class_spaces:
        sections = course.get("classSpaceAvailabilities")
        if isinstance(sections, list):
            total += len(sections)
    return total


def summarize_response(label: str, response: ApiResponse) -> str:
    """Format a concise terminal summary of an API response."""
    count = count_records(response.payload)
    count_str = f" records={count}" if count is not None else ""
    shape = (
        f"dict keys={list(response.payload.keys())[:8]}"
        if isinstance(response.payload, dict)
        else f"list len={len(response.payload)}"
        if isinstance(response.payload, list)
        else type(response.payload).__name__
    )
    return (
        f"[{label}] status={response.status_code} elapsed={response.elapsed_ms}ms"
        f"{count_str} fetched_at={response.fetched_at.isoformat()}\n"
        f"  headers={response.headers}\n"
        f"  shape={shape}"
    )


def append_snapshot_jsonl(
    path: Path,
    snapshot: SpaceAvailabilityPages,
    digest: str,
) -> None:
    """Append one timestamped quarter-wide space availability snapshot as JSONL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    first = snapshot.responses[0]
    last = snapshot.responses[-1]
    record = {
        "fetched_at": first.fetched_at.isoformat(),
        "completed_at": last.fetched_at.isoformat(),
        "endpoint": first.endpoint,
        "status_code": last.status_code,
        "pages_fetched": len(snapshot.responses),
        "requested_page_size": snapshot.requested_page_size,
        "reported_page_size": snapshot.reported_page_size,
        "reported_total": snapshot.reported_total,
        "elapsed_ms_total": round(sum(r.elapsed_ms for r in snapshot.responses), 2),
        "headers": first.headers,
        "course_count": len(snapshot.class_spaces),
        "section_count": count_sections(snapshot.class_spaces),
        "payload_sha256": digest,
        "class_spaces": snapshot.class_spaces,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def run_smoke(
    client: UCSBApiClient,
    *,
    quarter: str,
    subject: str,
    enroll_code: str | None,
    output_dir: Path,
) -> Path:
    """Call all three Curriculums v3 endpoints once and save raw responses."""
    search_resp = client.search_classes(quarter, subject_code=subject, page_size=5)
    print(summarize_response("classes/search", search_resp))

    resolved_code = enroll_code or extract_first_enroll_code(search_resp.payload)
    if not resolved_code:
        raise RuntimeError(
            "Could not extract an enrollCode from /v3/classes/search; "
            "pass --enroll-code explicitly."
        )

    section_resp = client.get_class_section(quarter, resolved_code)
    print(summarize_response(f"classsection/{resolved_code}", section_resp))

    space_resp = client.get_space_availability(quarter, enroll_code=resolved_code)
    print(summarize_response(f"classspaceavailability/{resolved_code}", space_resp))

    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"smoke_{quarter}_{resolved_code}.json"
    out_path.write_text(
        json.dumps(
            {
                "quarter": quarter,
                "subject": subject,
                "enroll_code": resolved_code,
                "classes_search": {
                    "fetched_at": search_resp.fetched_at.isoformat(),
                    "headers": search_resp.headers,
                    "payload": search_resp.payload,
                },
                "class_section": {
                    "fetched_at": section_resp.fetched_at.isoformat(),
                    "headers": section_resp.headers,
                    "payload": section_resp.payload,
                },
                "class_space_availability": {
                    "fetched_at": space_resp.fetched_at.isoformat(),
                    "headers": space_resp.headers,
                    "payload": space_resp.payload,
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Saved raw smoke output to {out_path}")
    return out_path


def run_poll(
    client: UCSBApiClient,
    *,
    quarter: str,
    interval_seconds: float,
    cycles: int,
    page_size: int = 100,
    output_dir: Path,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Path:
    """Poll quarter-wide space availability across all pages and log JSONL snapshots."""
    log_path = output_dir / f"space_snapshots_{quarter}.jsonl"
    previous_digest: str | None = None
    cycle = 0

    while cycles == 0 or cycle < cycles:
        cycle += 1
        snapshot = client.fetch_all_space_availability(quarter, page_size=page_size)
        digest = payload_digest(snapshot.class_spaces)
        append_snapshot_jsonl(log_path, snapshot, digest)

        if previous_digest is None:
            change_note = "initial"
        elif digest == previous_digest:
            change_note = "unchanged"
        else:
            change_note = "CHANGED"
        previous_digest = digest

        first = snapshot.responses[0]
        elapsed_total = round(sum(r.elapsed_ms for r in snapshot.responses), 2)
        section_count = count_sections(snapshot.class_spaces)
        print(
            f"[cycle {cycle}] fetched_at={first.fetched_at.isoformat()} "
            f"pages={len(snapshot.responses)} page_size={snapshot.reported_page_size} "
            f"courses={len(snapshot.class_spaces)}/{snapshot.reported_total} "
            f"sections={section_count} elapsed={elapsed_total}ms "
            f"sha256={digest[:12]} state={change_note}"
        )

        if cycles != 0 and cycle >= cycles:
            break
        sleep_fn(interval_seconds)

    print(f"Logged snapshots to {log_path}")
    return log_path


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the Week 1 probe."""
    parser = argparse.ArgumentParser(
        description="Test UCSB Academic Curriculums v3 endpoints and log space snapshots."
    )
    parser.add_argument(
        "--quarter",
        help="Academic quarter in YYYYQ format (defaults to UCSB_DEFAULT_QUARTER).",
    )
    parser.add_argument(
        "--subject",
        default="MATH",
        help="Subject code used for --smoke search (default: MATH).",
    )
    parser.add_argument(
        "--enroll-code",
        help="Specific 5-digit enrollCode for --smoke (auto-detected if omitted).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Directory for saved JSON/JSONL probe files (default: data/).",
    )

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--smoke",
        action="store_true",
        help="Run one request against each of the three v3 endpoints.",
    )
    mode.add_argument(
        "--poll",
        action="store_true",
        help="Repeatedly log quarter-wide classspaceavailability snapshots.",
    )

    parser.add_argument(
        "--interval",
        type=float,
        default=120.0,
        help="Seconds between --poll requests (default: 120).",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=5,
        help="Number of --poll cycles to run; 0 means run until interrupted (default: 5).",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=100,
        help="Requested pageSize per --poll request (default: 100).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Week 1 UCSB API probing."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.interval <= 0:
        parser.error("--interval must be positive.")
    if args.cycles < 0:
        parser.error("--cycles must be >= 0.")
    if args.page_size < 1:
        parser.error("--page-size must be >= 1.")

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    quarter = args.quarter or settings.ucsb_default_quarter

    try:
        with UCSBApiClient(
            settings.ucsb_api_key.get_secret_value(),
            base_url=settings.ucsb_base_url,
            timeout_seconds=settings.ucsb_timeout_seconds,
        ) as client:
            if args.smoke:
                run_smoke(
                    client,
                    quarter=quarter,
                    subject=args.subject,
                    enroll_code=args.enroll_code,
                    output_dir=args.output_dir,
                )
            else:
                run_poll(
                    client,
                    quarter=quarter,
                    interval_seconds=args.interval,
                    cycles=args.cycles,
                    page_size=args.page_size,
                    output_dir=args.output_dir,
                )
    except (ConfigError, UCSBApiError, RuntimeError) as exc:
        print(f"Probe failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped by user.")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
