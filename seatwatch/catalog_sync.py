"""Normalize UCSB catalog responses and sync sections into PostgreSQL."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any, Literal

import psycopg

from seatwatch.ucsb_client import UCSBApiClient

CANONICAL_DAYS = "MTWRFSU"
LEADING_INT_RE = re.compile(r"^(\d+)")


@dataclass(frozen=True)
class NormalizedSection:
    """Flattened, validated section record ready for PostgreSQL upsert."""

    quarter: str
    enroll_code: str
    course_id: str
    dept: str
    course_number: str
    course_num_int: int | None
    level: str
    title: str
    description: str | None
    section_code: str
    instruction_type: str | None
    days: str
    begin_time: time | None
    end_time: time | None
    times: str
    instructor: str
    instructors: list[dict[str, Any]]
    time_locations: list[dict[str, Any]]
    ge_codes: list[str]
    units: Decimal | None
    online_course: bool
    delivery_mode: Literal["in_person", "online", "hybrid"]
    enrolled_total: int | None
    max_enroll: int | None
    open_seats: int
    class_closed: bool
    course_cancelled: bool
    fetched_at: datetime


@dataclass(frozen=True)
class SyncStats:
    """Summary metrics from one catalog sync run."""

    quarter: str
    pages_fetched: int
    courses_fetched: int
    sections_upserted: int
    snapshots_inserted: int


def normalize_whitespace(value: str | None) -> str:
    """Collapse internal runs of whitespace and trim outer spaces."""
    if not value:
        return ""
    return " ".join(value.split())


def parse_course_parts(
    raw_course_id: str,
    subject_area: str | None = None,
    obj_level_code: str | None = None,
) -> tuple[str, str, str, int | None, str]:
    """Extract normalized course_id, dept, course_number, leading int, and level."""
    course_id = normalize_whitespace(raw_course_id)
    dept = normalize_whitespace(subject_area).upper()

    if dept and course_id.upper().startswith(f"{dept} "):
        course_number = course_id[len(dept) :].strip()
    elif " " in course_id:
        parts = course_id.rsplit(" ", 1)
        dept = dept or parts[0].strip().upper()
        course_number = parts[1].strip()
    else:
        dept = dept or course_id.upper()
        course_number = ""

    match = LEADING_INT_RE.match(course_number)
    course_num_int = int(match.group(1)) if match else None

    obj_code = normalize_whitespace(obj_level_code).upper()
    if obj_code == "G" or (course_num_int is not None and course_num_int >= 200):
        level = "grad"
    elif course_num_int is not None and course_num_int >= 100:
        level = "upper"
    else:
        level = "lower"

    return course_id, dept, course_number, course_num_int, level


def _parse_hhmm(raw: str | None) -> time | None:
    """Parse UCSB HH:MM 24-hour time string into a datetime.time object."""
    cleaned = normalize_whitespace(raw)
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%H:%M").time()
    except ValueError:
        return None


def _ordered_days(raw_days: str | None) -> str:
    """Extract valid day letters in canonical MTWRFSU order."""
    if not raw_days:
        return ""
    letters = {ch for ch in raw_days.upper() if ch in CANONICAL_DAYS}
    return "".join(day for day in CANONICAL_DAYS if day in letters)


def normalize_schedule(
    time_locations: list[dict[str, Any]] | None,
) -> tuple[str, time | None, time | None, str]:
    """Normalize meeting days, earliest begin_time, latest end_time, and display text."""
    locations = [loc for loc in (time_locations or []) if isinstance(loc, dict)]
    day_letters: set[str] = set()
    begins: list[time] = []
    ends: list[time] = []
    slots: list[str] = []

    for loc in locations:
        slot_days = _ordered_days(loc.get("days"))
        day_letters.update(slot_days)
        begin = _parse_hhmm(loc.get("beginTime"))
        end = _parse_hhmm(loc.get("endTime"))
        if begin is not None:
            begins.append(begin)
        if end is not None:
            ends.append(end)

        if slot_days and begin and end:
            slot_label = f"{slot_days} {begin.strftime('%H:%M')}-{end.strftime('%H:%M')}"
        elif begin and end:
            slot_label = f"{begin.strftime('%H:%M')}-{end.strftime('%H:%M')}"
        elif slot_days:
            slot_label = slot_days
        elif normalize_whitespace(loc.get("building")).upper() == "ON":
            room = normalize_whitespace(loc.get("room")).upper()
            slot_label = "Online (Async)" if room == "ASYNC" else "Online"
        else:
            continue

        if slot_label not in slots:
            slots.append(slot_label)

    days = "".join(day for day in CANONICAL_DAYS if day in day_letters)
    earliest_begin = min(begins) if begins else None
    latest_end = max(ends) if ends else None
    times_text = "; ".join(slots) if slots else "TBA"
    return days, earliest_begin, latest_end, times_text


def extract_primary_instructor(instructors: list[dict[str, Any]] | None) -> str:
    """Choose the primary instructor in charge, falling back to the first entry or TBA."""
    entries = [item for item in (instructors or []) if isinstance(item, dict)]
    for item in entries:
        fn_code = normalize_whitespace(item.get("functionCode")).lower()
        name = normalize_whitespace(item.get("instructor"))
        if name and "in charge" in fn_code and "not in charge" not in fn_code:
            return name
    for item in entries:
        name = normalize_whitespace(item.get("instructor"))
        if name:
            return name
    return "TBA"


def compute_open_seats(
    *,
    enrolled_total: int | None,
    max_enroll: int | None,
    class_closed: bool,
    course_cancelled: bool,
) -> int:
    """Compute open seats safely accounting for UCSB null-zero, closed, and over-enrolled cases."""
    if class_closed or course_cancelled or max_enroll is None:
        return 0
    enrolled = 0 if enrolled_total is None else enrolled_total
    return max(0, max_enroll - enrolled)


def classify_delivery_mode(
    time_locations: list[dict[str, Any]] | None,
    *,
    online_course: bool,
) -> Literal["in_person", "online", "hybrid"]:
    """Classify a section as in_person, online, or hybrid from UCSB metadata."""
    locations = [loc for loc in (time_locations or []) if isinstance(loc, dict)]
    buildings = [normalize_whitespace(loc.get("building")).upper() for loc in locations]
    has_online_loc = any(b == "ON" for b in buildings)
    has_physical_loc = any(b and b != "ON" for b in buildings)

    has_online = bool(online_course) or has_online_loc
    if has_online and has_physical_loc:
        return "hybrid"
    if has_online:
        return "online"
    return "in_person"


def _is_truthy_flag(raw: Any) -> bool:
    """Treat non-empty UCSB flag strings (e.g. 'Y', 'C') as True."""
    return bool(normalize_whitespace(str(raw))) if raw is not None else False


def normalize_classes_payload(
    courses: list[dict[str, Any]],
    *,
    default_quarter: str,
    fetched_at: datetime,
) -> list[NormalizedSection]:
    """Flatten UCSB /v3/classes/search course dicts into deduplicated NormalizedSection items."""
    by_key: dict[tuple[str, str], NormalizedSection] = {}

    for course in courses:
        quarter = normalize_whitespace(course.get("quarter")) or default_quarter
        course_id, dept, course_number, course_num_int, level = parse_course_parts(
            course.get("courseId", ""),
            course.get("subjectArea") or course.get("deptCode"),
            course.get("objLevelCode"),
        )
        title = normalize_whitespace(course.get("title")) or course_id
        description = normalize_whitespace(course.get("description")) or None

        raw_units = course.get("unitsFixed")
        if raw_units is None:
            raw_units = course.get("unitsVariableLow")
        units = Decimal(str(raw_units)) if raw_units is not None else None

        ge_codes = sorted(
            {
                normalize_whitespace(entry.get("geCode")).upper()
                for entry in (course.get("generalEducation") or [])
                if isinstance(entry, dict) and normalize_whitespace(entry.get("geCode"))
            }
        )

        for section in course.get("classSections") or []:
            if not isinstance(section, dict):
                continue
            enroll_code = normalize_whitespace(section.get("enrollCode"))
            if not enroll_code:
                continue

            time_locations = [
                loc for loc in (section.get("timeLocations") or []) if isinstance(loc, dict)
            ]
            instructors = [
                inst for inst in (section.get("instructors") or []) if isinstance(inst, dict)
            ]
            days, begin_time, end_time, times_text = normalize_schedule(time_locations)
            instructor = extract_primary_instructor(instructors)
            online_course = bool(course.get("onLineCourse"))
            delivery_mode = classify_delivery_mode(
                time_locations,
                online_course=online_course,
            )
            class_closed = _is_truthy_flag(section.get("classClosed"))
            course_cancelled = _is_truthy_flag(section.get("courseCancelled"))
            enrolled_total = section.get("enrolledTotal")
            max_enroll = section.get("maxEnroll")
            open_seats = compute_open_seats(
                enrolled_total=enrolled_total,
                max_enroll=max_enroll,
                class_closed=class_closed,
                course_cancelled=course_cancelled,
            )

            normalized = NormalizedSection(
                quarter=quarter,
                enroll_code=enroll_code,
                course_id=course_id,
                dept=dept,
                course_number=course_number,
                course_num_int=course_num_int,
                level=level,
                title=title,
                description=description,
                section_code=normalize_whitespace(section.get("section")),
                instruction_type=normalize_whitespace(
                    section.get("typeInstruction") or course.get("instructionType")
                )
                or None,
                days=days,
                begin_time=begin_time,
                end_time=end_time,
                times=times_text,
                instructor=instructor,
                instructors=instructors,
                time_locations=time_locations,
                ge_codes=ge_codes,
                units=units,
                online_course=online_course,
                delivery_mode=delivery_mode,
                enrolled_total=enrolled_total,
                max_enroll=max_enroll,
                open_seats=open_seats,
                class_closed=class_closed,
                course_cancelled=course_cancelled,
                fetched_at=fetched_at,
            )
            by_key[(quarter, enroll_code)] = normalized

    return list(by_key.values())


UPSERT_SECTION_SQL = """
INSERT INTO sections (
    quarter, enroll_code, course_id, dept, course_number, course_num_int, level,
    title, description, section_code, instruction_type, days, begin_time, end_time,
    times, instructor, instructors, time_locations, ge_codes, units, online_course,
    delivery_mode, max_enroll, class_closed, course_cancelled, synced_at
)
VALUES (
    %s, %s, %s, %s, %s, %s, %s,
    %s, %s, %s, %s, %s, %s, %s,
    %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s,
    %s, %s, %s, %s, %s
)
ON CONFLICT (quarter, enroll_code) DO UPDATE SET
    course_id = EXCLUDED.course_id,
    dept = EXCLUDED.dept,
    course_number = EXCLUDED.course_number,
    course_num_int = EXCLUDED.course_num_int,
    level = EXCLUDED.level,
    title = EXCLUDED.title,
    description = EXCLUDED.description,
    section_code = EXCLUDED.section_code,
    instruction_type = EXCLUDED.instruction_type,
    days = EXCLUDED.days,
    begin_time = EXCLUDED.begin_time,
    end_time = EXCLUDED.end_time,
    times = EXCLUDED.times,
    instructor = EXCLUDED.instructor,
    instructors = EXCLUDED.instructors,
    time_locations = EXCLUDED.time_locations,
    ge_codes = EXCLUDED.ge_codes,
    units = EXCLUDED.units,
    online_course = EXCLUDED.online_course,
    delivery_mode = EXCLUDED.delivery_mode,
    max_enroll = EXCLUDED.max_enroll,
    class_closed = EXCLUDED.class_closed,
    course_cancelled = EXCLUDED.course_cancelled,
    synced_at = EXCLUDED.synced_at
"""


def upsert_sections_and_snapshots(
    conn: psycopg.Connection[Any],
    quarter: str,
    sections: list[NormalizedSection],
) -> tuple[int, int]:
    """Upsert normalized sections and append changed space snapshots in one transaction."""
    if not sections:
        return 0, 0

    section_rows = [
        (
            sec.quarter,
            sec.enroll_code,
            sec.course_id,
            sec.dept,
            sec.course_number,
            sec.course_num_int,
            sec.level,
            sec.title,
            sec.description,
            sec.section_code,
            sec.instruction_type,
            sec.days,
            sec.begin_time,
            sec.end_time,
            sec.times,
            sec.instructor,
            json.dumps(sec.instructors),
            json.dumps(sec.time_locations),
            sec.ge_codes,
            sec.units,
            sec.online_course,
            sec.delivery_mode,
            sec.max_enroll,
            sec.class_closed,
            sec.course_cancelled,
            sec.fetched_at,
        )
        for sec in sections
    ]

    with conn.cursor() as cur:
        cur.executemany(UPSERT_SECTION_SQL, section_rows)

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
        latest_by_code = {row[0]: (row[1], row[2], row[3]) for row in cur.fetchall()}

        snapshot_rows = [
            (
                sec.quarter,
                sec.enroll_code,
                sec.enrolled_total,
                sec.max_enroll,
                sec.open_seats,
                sec.fetched_at,
            )
            for sec in sections
            if latest_by_code.get(sec.enroll_code)
            != (sec.enrolled_total, sec.max_enroll, sec.open_seats)
        ]

        if snapshot_rows:
            cur.executemany(
                """
                INSERT INTO space_snapshots (
                    quarter, enroll_code, enrolled_total, max_enroll, open_seats, fetched_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                snapshot_rows,
            )

    conn.commit()
    return len(section_rows), len(snapshot_rows)


def sync_quarter_catalog(
    conn: psycopg.Connection[Any],
    client: UCSBApiClient,
    quarter: str,
    *,
    subject_code: str | None = None,
    page_size: int = 500,
) -> SyncStats:
    """Fetch a quarter's catalog from UCSB and store sections + space snapshots."""
    pages = client.fetch_all_classes(
        quarter,
        subject_code=subject_code,
        page_size=page_size,
    )
    fetched_at = pages.responses[-1].fetched_at if pages.responses else datetime.now(UTC)
    normalized = normalize_classes_payload(
        pages.classes,
        default_quarter=quarter,
        fetched_at=fetched_at,
    )
    upserted, inserted = upsert_sections_and_snapshots(conn, quarter, normalized)
    return SyncStats(
        quarter=quarter,
        pages_fetched=len(pages.responses),
        courses_fetched=len(pages.classes),
        sections_upserted=upserted,
        snapshots_inserted=inserted,
    )
