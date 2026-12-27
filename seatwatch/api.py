"""FastAPI application exposing UCSB section search and watch alert endpoints."""

from __future__ import annotations

import html
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import time
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ValidationError

from seatwatch.config import ConfigError, Settings, load_settings, validate_quarter
from seatwatch.db import apply_migrations, create_pool
from seatwatch.email_sender import (
    EmailSender,
    EmailSendError,
    FileOutboxEmailSender,
    build_email_sender,
    build_verification_email,
)
from seatwatch.search import (
    CoursesPage,
    GeCodeCount,
    SectionFilter,
    SectionsPage,
    list_departments,
    list_ge_codes,
    list_quarters,
    search_courses,
    search_sections,
)
from seatwatch.watches import (
    InvalidEmailError,
    SectionNotFoundError,
    confirm_email_token,
    create_watch,
    unsubscribe_by_token,
)


class HealthResponse(BaseModel):
    """Health-check payload confirming database connectivity."""

    status: Literal["ok"]


class QuartersResponse(BaseModel):
    """Available quarters cached in Postgres."""

    quarters: list[str]


class DepartmentsResponse(BaseModel):
    """Distinct departments cached for a quarter."""

    quarter: str
    departments: list[str]


class GeCodesResponse(BaseModel):
    """Distinct GE codes cached for a quarter."""

    quarter: str
    ge_codes: list[GeCodeCount]


def _parse_section_filters(
    *,
    quarter: str,
    dept: str | None,
    course_id: str | None,
    ge: list[str] | None,
    level: Literal["lower", "upper", "grad"] | None,
    delivery_mode: Literal["in_person", "online", "hybrid"] | None,
    exclude_days: list[str] | None,
    start_after: time | None,
    end_before: time | None,
    instructor: str | None,
    q: str | None,
    instruction_type: str | None,
    only_open: bool,
    limit: int,
    offset: int,
) -> SectionFilter:
    try:
        return SectionFilter(
            quarter=quarter,
            dept=dept,
            course_id=course_id,
            ge=ge or [],
            level=level,
            delivery_mode=delivery_mode,
            exclude_days=exclude_days or [],
            start_after=start_after,
            end_before=end_before,
            instructor=instructor,
            q=q,
            instruction_type=instruction_type,
            only_open=only_open,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        errors = [
            {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
            for err in exc.errors()
        ]
        raise HTTPException(status_code=422, detail=errors) from exc


class CreateWatchRequest(BaseModel):
    """Payload submitted when tapping 'Alert me' on a section."""

    email: str
    quarter: str
    enroll_code: str


class CreateWatchResponse(BaseModel):
    """Result returned when a watch is created or reactivated."""

    watch_id: int
    email: str
    email_verified: bool
    quarter: str
    enroll_code: str
    course_id: str
    message: str


class WatchesStatusResponse(BaseModel):
    """Whether live email delivery is configured for seat alerts."""

    live_email_enabled: bool


def _render_status_page(*, title: str, heading: str, body: str, web_base_url: str) -> str:
    safe_title = html.escape(title)
    safe_heading = html.escape(heading)
    safe_body = html.escape(body)
    safe_url = html.escape(web_base_url, quote=True)
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{safe_title} | SeatWatch</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;"
        "padding:0 1rem;color:#132033;line-height:1.5}a{color:#003660;font-weight:600}</style>"
        f"</head><body><main><h1>{safe_heading}</h1><p>{safe_body}</p>"
        f"<p><a href='{safe_url}'>Back to SeatWatch search</a></p></main></body></html>"
    )


def get_db_conn(request: Request) -> Iterator[psycopg.Connection]:
    """Yield a pooled PostgreSQL connection for the lifetime of a request."""
    pool: ConnectionPool = request.app.state.pool
    with pool.connection() as conn:
        yield conn


def create_app(
    settings: Settings | None = None,
    *,
    email_sender: EmailSender | None = None,
) -> FastAPI:
    """Construct and configure the SeatWatch FastAPI application."""
    resolved = settings or load_settings(require_ucsb_key=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        database_url = resolved.database_url.get_secret_value()
        apply_migrations(database_url)
        pool = create_pool(database_url)
        app.state.pool = pool
        app.state.settings = resolved
        app.state.email_sender = email_sender or build_email_sender(resolved)
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(
        title="SeatWatch API",
        version="0.1.0",
        description="Search UCSB class sections and subscribe to seat alerts.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.get("/health", response_model=HealthResponse)
    def health(conn: Annotated[psycopg.Connection, Depends(get_db_conn)]) -> HealthResponse:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        except psycopg.Error as exc:
            raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc
        return HealthResponse(status="ok")

    @app.get("/quarters", response_model=QuartersResponse)
    def quarters(conn: Annotated[psycopg.Connection, Depends(get_db_conn)]) -> QuartersResponse:
        return QuartersResponse(quarters=list_quarters(conn))

    @app.get("/departments", response_model=DepartmentsResponse)
    def departments(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        quarter: str = resolved.ucsb_default_quarter,
    ) -> DepartmentsResponse:
        try:
            validated_quarter = validate_quarter(quarter)
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return DepartmentsResponse(
            quarter=validated_quarter,
            departments=list_departments(conn, validated_quarter),
        )

    @app.get("/ge-codes", response_model=GeCodesResponse)
    def ge_codes(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        quarter: str = resolved.ucsb_default_quarter,
    ) -> GeCodesResponse:
        try:
            validated_quarter = validate_quarter(quarter)
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return GeCodesResponse(
            quarter=validated_quarter,
            ge_codes=list_ge_codes(conn, validated_quarter),
        )

    @app.get("/courses", response_model=CoursesPage)
    def get_courses(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        quarter: str = resolved.ucsb_default_quarter,
        dept: str | None = None,
        course_id: str | None = None,
        ge: Annotated[list[str] | None, Query()] = None,
        level: Literal["lower", "upper", "grad"] | None = None,
        delivery_mode: Literal["in_person", "online", "hybrid"] | None = None,
        exclude_days: Annotated[list[str] | None, Query()] = None,
        start_after: time | None = None,
        end_before: time | None = None,
        instructor: str | None = None,
        q: str | None = None,
        instruction_type: str | None = None,
        only_open: bool = False,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> CoursesPage:
        filters = _parse_section_filters(
            quarter=quarter,
            dept=dept,
            course_id=course_id,
            ge=ge,
            level=level,
            delivery_mode=delivery_mode,
            exclude_days=exclude_days,
            start_after=start_after,
            end_before=end_before,
            instructor=instructor,
            q=q,
            instruction_type=instruction_type,
            only_open=only_open,
            limit=limit,
            offset=offset,
        )
        return search_courses(conn, filters)

    @app.get("/sections", response_model=SectionsPage)
    def get_sections(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        quarter: str = resolved.ucsb_default_quarter,
        dept: str | None = None,
        course_id: str | None = None,
        ge: Annotated[list[str] | None, Query()] = None,
        level: Literal["lower", "upper", "grad"] | None = None,
        delivery_mode: Literal["in_person", "online", "hybrid"] | None = None,
        exclude_days: Annotated[list[str] | None, Query()] = None,
        start_after: time | None = None,
        end_before: time | None = None,
        instructor: str | None = None,
        q: str | None = None,
        instruction_type: str | None = None,
        only_open: bool = False,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> SectionsPage:
        filters = _parse_section_filters(
            quarter=quarter,
            dept=dept,
            course_id=course_id,
            ge=ge,
            level=level,
            delivery_mode=delivery_mode,
            exclude_days=exclude_days,
            start_after=start_after,
            end_before=end_before,
            instructor=instructor,
            q=q,
            instruction_type=instruction_type,
            only_open=only_open,
            limit=limit,
            offset=offset,
        )
        return search_sections(conn, filters)

    @app.get("/watches/status", response_model=WatchesStatusResponse)
    def watches_status(request: Request) -> WatchesStatusResponse:
        sender: EmailSender = request.app.state.email_sender
        return WatchesStatusResponse(
            live_email_enabled=not isinstance(sender, FileOutboxEmailSender)
        )

    @app.post("/watches", response_model=CreateWatchResponse, status_code=201)
    def post_watch(
        payload: CreateWatchRequest,
        request: Request,
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
    ) -> CreateWatchResponse:
        try:
            validated_quarter = validate_quarter(payload.quarter)
            result = create_watch(
                conn,
                email=payload.email,
                quarter=validated_quarter,
                enroll_code=payload.enroll_code,
            )
        except (ConfigError, InvalidEmailError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except SectionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if not result.email_verified and result.verify_token:
            confirm_url = (
                f"{resolved.app_base_url}/watches/confirm?token={result.verify_token}"
            )
            sender: EmailSender = request.app.state.email_sender
            try:
                sender.send(
                    build_verification_email(
                        to_email=result.email,
                        confirm_url=confirm_url,
                        course_id=result.course_id,
                        enroll_code=result.enroll_code,
                    )
                )
            except EmailSendError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Watch saved, but failed to send confirmation email: {exc}",
                ) from exc
            if isinstance(sender, FileOutboxEmailSender):
                message = (
                    f"Watch saved in demo mode for {result.course_id} ({result.enroll_code}). "
                    "Live email delivery is off (no Resend sender domain configured), so no "
                    "confirmation email was sent to your inbox."
                )
            else:
                message = (
                    f"Check {result.email} for a one-click confirmation link to activate "
                    f"alerts for {result.course_id} ({result.enroll_code})."
                )
        else:
            message = (
                f"Alert active for {result.course_id} ({result.enroll_code}). "
                f"We'll email {result.email} if a seat opens."
            )

        return CreateWatchResponse(
            watch_id=result.watch_id,
            email=result.email,
            email_verified=result.email_verified,
            quarter=result.quarter,
            enroll_code=result.enroll_code,
            course_id=result.course_id,
            message=message,
        )

    @app.get("/watches/confirm")
    def confirm_watch_email(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        token: str = Query(..., min_length=1),
        format: Literal["html", "json"] = "html",
    ) -> Response:
        result = confirm_email_token(conn, token)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail="Invalid or already-used confirmation link.",
            )
        if format == "json":
            return JSONResponse(
                {
                    "verified": True,
                    "email": result.email,
                    "active_watch_count": result.active_watch_count,
                }
            )
        body_text = (
            f"Your email ({result.email}) is verified. "
            f"You now have {result.active_watch_count} active seat watch(es)."
        )
        return HTMLResponse(
            _render_status_page(
                title="Email Verified",
                heading="Email confirmed!",
                body=body_text,
                web_base_url=resolved.web_base_url,
            )
        )

    @app.get("/watches/unsubscribe")
    def unsubscribe_watch(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        token: str = Query(..., min_length=1),
        format: Literal["html", "json"] = "html",
    ) -> Response:
        result = unsubscribe_by_token(conn, token)
        if result is None:
            raise HTTPException(status_code=404, detail="Invalid unsubscribe link.")
        if format == "json":
            return JSONResponse(
                {
                    "unsubscribed": True,
                    "watch_id": result.watch_id,
                    "quarter": result.quarter,
                    "enroll_code": result.enroll_code,
                    "course_id": result.course_id,
                }
            )
        body_text = (
            f"You have been unsubscribed from SeatWatch alerts for "
            f"{result.course_id} (enroll code {result.enroll_code})."
        )
        return HTMLResponse(
            _render_status_page(
                title="Unsubscribed",
                heading="Unsubscribed",
                body=body_text,
                web_base_url=resolved.web_base_url,
            )
        )

    return app


app = create_app()
