"""Parameterized PostgreSQL queries for searching cached UCSB courses and sections."""

from __future__ import annotations

import re
from datetime import datetime, time
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field, field_validator

from seatwatch.catalog_sync import CANONICAL_DAYS
from seatwatch.config import ConfigError, validate_quarter

GE_TOKEN_RE = re.compile(r"^[A-Z0-9]+$")


class SectionFilter(BaseModel):
    """Validated query parameters for GET /sections and GET /courses."""

    quarter: str = "20271"
    dept: str | None = None
    course_id: str | None = None
    ge: list[str] = Field(default_factory=list)
    level: Literal["lower", "upper", "grad"] | None = None
    delivery_mode: Literal["in_person", "online", "hybrid"] | None = None
    exclude_days: list[str] = Field(default_factory=list)
    start_after: time | None = None
    end_before: time | None = None
    instructor: str | None = None
    q: str | None = None
    instruction_type: str | None = None
    only_open: bool = False
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)

    @field_validator("quarter")
    @classmethod
    def _check_quarter(cls, value: str) -> str:
        try:
            return validate_quarter(value)
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("dept", "instruction_type", "course_id")
    @classmethod
    def _normalize_upper_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split()).upper()
        return cleaned or None

    @field_validator("instructor", "q")
    @classmethod
    def _normalize_text_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        return cleaned or None

    @field_validator("ge")
    @classmethod
    def _validate_ge(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in values:
            for token in raw.split(","):
                code = token.strip().upper()
                if not code:
                    continue
                if not GE_TOKEN_RE.match(code):
                    raise ValueError(f"Invalid GE code {code!r}: expected letters/digits.")
                if code not in normalized:
                    normalized.append(code)
        return normalized

    @field_validator("exclude_days")
    @classmethod
    def _validate_exclude_days(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in values:
            for token in raw.split(","):
                day = token.strip().upper()
                if not day:
                    continue
                if len(day) != 1 or day not in CANONICAL_DAYS:
                    raise ValueError(
                        f"Invalid day code {day!r}; expected one of {', '.join(CANONICAL_DAYS)}."
                    )
                if day not in normalized:
                    normalized.append(day)
        return normalized


class SectionRecord(BaseModel):
    """Serialized section row joined with latest seat availability."""

    quarter: str
    enroll_code: str
    course_id: str
    dept: str
    course_number: str
    level: Literal["lower", "upper", "grad"]
    title: str
    section_code: str
    instruction_type: str | None
    days: str
    times: str
    begin_time: time | None
    end_time: time | None
    instructor: str
    units: float | None
    ge_codes: list[str]
    delivery_mode: Literal["in_person", "online", "hybrid"]
    max_enroll: int | None
    enrolled_total: int | None
    open_seats: int
    class_closed: bool
    course_cancelled: bool
    snapshot_fetched_at: datetime | None


class SectionsPage(BaseModel):
    """Paginated response returned by GET /sections."""

    total: int
    limit: int
    offset: int
    sections: list[SectionRecord]


class CourseSummary(BaseModel):
    """Course-level summary aggregated across cached sections."""

    quarter: str
    course_id: str
    dept: str
    course_number: str
    level: Literal["lower", "upper", "grad"]
    title: str
    units: float | None
    ge_codes: list[str]
    delivery_mode: Literal["in_person", "online", "hybrid"]
    section_count: int
    open_sections: int


class CoursesPage(BaseModel):
    """Paginated response returned by GET /courses."""

    total: int
    limit: int
    offset: int
    courses: list[CourseSummary]


class GeCodeCount(BaseModel):
    """Distinct GE code and number of courses satisfying it."""

    code: str
    course_count: int


LATEST_SNAPSHOT_JOIN = """
LEFT JOIN LATERAL (
    SELECT enrolled_total, max_enroll, open_seats, fetched_at
    FROM space_snapshots sp
    WHERE sp.quarter = s.quarter
      AND sp.enroll_code = s.enroll_code
    ORDER BY sp.fetched_at DESC, sp.id DESC
    LIMIT 1
) latest ON TRUE
"""

COURSE_DELIVERY_MODE_SQL = """
CASE
    WHEN BOOL_OR(s.delivery_mode = 'hybrid')
      OR (
          BOOL_OR(s.delivery_mode = 'online')
          AND BOOL_OR(s.delivery_mode = 'in_person')
      )
    THEN 'hybrid'
    WHEN BOOL_OR(s.delivery_mode = 'online')
    THEN 'online'
    ELSE 'in_person'
END
""".strip()


def _build_where_clause(
    filters: SectionFilter,
    *,
    include_delivery_mode: bool = True,
) -> tuple[str, list[Any], bool]:
    """Build parameterized WHERE conditions and indicate whether snapshot join is required."""
    clauses = ["s.quarter = %s"]
    params: list[Any] = [filters.quarter]
    needs_snapshot_join = False

    if filters.dept:
        clauses.append("s.dept = %s")
        params.append(filters.dept)

    if filters.course_id:
        clauses.append("UPPER(s.course_id) = %s")
        params.append(filters.course_id)

    if "ANY" in filters.ge:
        clauses.append("cardinality(s.ge_codes) > 0")

    specific_ge = [code for code in filters.ge if code != "ANY"]
    if specific_ge:
        clauses.append("s.ge_codes @> %s::text[]")
        params.append(specific_ge)

    if filters.level:
        clauses.append("s.level = %s")
        params.append(filters.level)

    if include_delivery_mode and filters.delivery_mode:
        clauses.append("s.delivery_mode = %s")
        params.append(filters.delivery_mode)

    for day in filters.exclude_days:
        clauses.append("s.days NOT LIKE %s")
        params.append(f"%{day}%")

    if filters.start_after is not None:
        clauses.append("s.begin_time >= %s")
        params.append(filters.start_after)

    if filters.end_before is not None:
        clauses.append("s.end_time <= %s")
        params.append(filters.end_before)

    if filters.instructor:
        clauses.append("s.instructor ILIKE %s")
        params.append(f"%{filters.instructor}%")

    if filters.instruction_type:
        clauses.append("s.instruction_type = %s")
        params.append(filters.instruction_type)

    if filters.q:
        like_term = f"%{filters.q}%"
        clauses.append(
            "(s.course_id ILIKE %s OR s.title ILIKE %s "
            "OR s.instructor ILIKE %s OR s.enroll_code = %s)"
        )
        params.extend([like_term, like_term, like_term, filters.q])

    if filters.only_open:
        needs_snapshot_join = True
        clauses.append("NOT s.class_closed")
        clauses.append("NOT s.course_cancelled")
        clauses.append("COALESCE(latest.open_seats, 0) > 0")

    return " AND ".join(clauses), params, needs_snapshot_join


def search_sections(conn: psycopg.Connection[Any], filters: SectionFilter) -> SectionsPage:
    """Query cached sections joined with the latest space snapshot per section."""
    where_sql, where_params, needs_snapshot_join = _build_where_clause(filters)
    count_join = LATEST_SNAPSHOT_JOIN if needs_snapshot_join else ""

    count_sql = f"""
        SELECT COUNT(*) AS total
        FROM sections s
        {count_join}
        WHERE {where_sql}
    """

    data_sql = f"""
        SELECT
            s.quarter,
            s.enroll_code,
            s.course_id,
            s.dept,
            s.course_number,
            s.level,
            s.title,
            s.section_code,
            s.instruction_type,
            s.days,
            s.times,
            s.begin_time,
            s.end_time,
            s.instructor,
            s.units::float8 AS units,
            s.ge_codes,
            s.delivery_mode,
            COALESCE(latest.max_enroll, s.max_enroll) AS max_enroll,
            latest.enrolled_total,
            CASE
                WHEN s.class_closed OR s.course_cancelled THEN 0
                ELSE COALESCE(latest.open_seats, 0)
            END AS open_seats,
            s.class_closed,
            s.course_cancelled,
            latest.fetched_at AS snapshot_fetched_at
        FROM sections s
        {LATEST_SNAPSHOT_JOIN}
        WHERE {where_sql}
        ORDER BY s.dept, s.course_num_int NULLS LAST, s.course_number, s.section_code, s.enroll_code
        LIMIT %s OFFSET %s
    """

    with conn.cursor() as cur:
        cur.execute(count_sql, where_params)
        count_row = cur.fetchone()
        total = int(count_row["total"] if isinstance(count_row, dict) else count_row[0])

        cur.execute(data_sql, [*where_params, filters.limit, filters.offset])
        rows = cur.fetchall()

    sections = [SectionRecord.model_validate(row) for row in rows]
    return SectionsPage(
        total=total,
        limit=filters.limit,
        offset=filters.offset,
        sections=sections,
    )


def search_courses(conn: psycopg.Connection[Any], filters: SectionFilter) -> CoursesPage:
    """Query cached courses aggregated across matching sections."""
    # Evaluate course delivery_mode after section grouping so mixed online + in-person
    # courses stay 'hybrid' rather than shrinking to matching individual sections.
    where_sql, where_params, needs_snapshot_join = _build_where_clause(
        filters,
        include_delivery_mode=False,
    )
    count_join = LATEST_SNAPSHOT_JOIN if needs_snapshot_join else ""
    having_sql = f"HAVING ({COURSE_DELIVERY_MODE_SQL}) = %s" if filters.delivery_mode else ""
    having_params = [filters.delivery_mode] if filters.delivery_mode else []

    count_sql = f"""
        SELECT COUNT(*) AS total
        FROM (
            SELECT 1
            FROM sections s
            {count_join}
            WHERE {where_sql}
            GROUP BY s.quarter, s.dept, s.course_id
            {having_sql}
        ) sub
    """

    data_sql = f"""
        SELECT
            s.quarter,
            s.course_id,
            s.dept,
            MIN(s.course_number) AS course_number,
            MIN(s.level) AS level,
            MIN(s.title) AS title,
            MAX(s.units)::float8 AS units,
            s.ge_codes,
            {COURSE_DELIVERY_MODE_SQL} AS delivery_mode,
            COUNT(*) AS section_count,
            COUNT(*) FILTER (
                WHERE NOT s.class_closed
                  AND NOT s.course_cancelled
                  AND COALESCE(latest.open_seats, 0) > 0
            ) AS open_sections,
            MIN(s.course_num_int) AS sort_num
        FROM sections s
        {LATEST_SNAPSHOT_JOIN}
        WHERE {where_sql}
        GROUP BY s.quarter, s.dept, s.course_id, s.ge_codes
        {having_sql}
        ORDER BY s.dept, sort_num NULLS LAST, s.course_id
        LIMIT %s OFFSET %s
    """

    with conn.cursor() as cur:
        cur.execute(count_sql, [*where_params, *having_params])
        count_row = cur.fetchone()
        total = int(count_row["total"] if isinstance(count_row, dict) else count_row[0])

        cur.execute(data_sql, [*where_params, *having_params, filters.limit, filters.offset])
        rows = cur.fetchall()

    courses = [CourseSummary.model_validate(row) for row in rows]
    return CoursesPage(
        total=total,
        limit=filters.limit,
        offset=filters.offset,
        courses=courses,
    )


def list_ge_codes(conn: psycopg.Connection[Any], quarter: str) -> list[GeCodeCount]:
    """Return sorted distinct GE codes and matching course counts for a quarter."""
    validated_quarter = validate_quarter(quarter)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g AS code, COUNT(DISTINCT s.course_id) AS course_count
            FROM sections s, unnest(s.ge_codes) AS g
            WHERE s.quarter = %s
            GROUP BY g
            ORDER BY g
            """,
            (validated_quarter,),
        )
        rows = cur.fetchall()
    return [
        GeCodeCount(
            code=(row["code"] if isinstance(row, dict) else row[0]),
            course_count=int(row["course_count"] if isinstance(row, dict) else row[1]),
        )
        for row in rows
    ]


def list_departments(conn: psycopg.Connection[Any], quarter: str) -> list[str]:
    """Return sorted distinct departments cached for a quarter."""
    validated_quarter = validate_quarter(quarter)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT dept FROM sections WHERE quarter = %s ORDER BY dept",
            (validated_quarter,),
        )
        rows = cur.fetchall()
    return [row["dept"] if isinstance(row, dict) else row[0] for row in rows]


def list_quarters(conn: psycopg.Connection[Any]) -> list[str]:
    """Return cached quarters ordered newest-first."""
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT quarter FROM sections ORDER BY quarter DESC")
        rows = cur.fetchall()
    return [row["quarter"] if isinstance(row, dict) else row[0] for row in rows]
