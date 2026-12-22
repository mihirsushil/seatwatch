"""FastAPI application exposing cached UCSB section search endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import time
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ValidationError

from seatwatch.config import ConfigError, Settings, load_settings, validate_quarter
from seatwatch.db import apply_migrations, create_pool
from seatwatch.search import (
    SectionFilter,
    SectionsPage,
    list_departments,
    list_quarters,
    search_sections,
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


def get_db_conn(request: Request) -> Iterator[psycopg.Connection]:
    """Yield a pooled PostgreSQL connection for the lifetime of a request."""
    pool: ConnectionPool = request.app.state.pool
    with pool.connection() as conn:
        yield conn


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construct and configure the SeatWatch FastAPI application."""
    resolved = settings or load_settings(require_ucsb_key=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        database_url = resolved.database_url.get_secret_value()
        apply_migrations(database_url)
        pool = create_pool(database_url)
        app.state.pool = pool
        app.state.settings = resolved
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(
        title="SeatWatch API",
        version="0.1.0",
        description="Search UCSB class sections and seat availability.",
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

    @app.get("/sections", response_model=SectionsPage)
    def get_sections(
        conn: Annotated[psycopg.Connection, Depends(get_db_conn)],
        quarter: str = resolved.ucsb_default_quarter,
        dept: str | None = None,
        level: Literal["lower", "upper", "grad"] | None = None,
        exclude_days: Annotated[list[str] | None, Query()] = None,
        start_after: time | None = None,
        end_before: time | None = None,
        instructor: str | None = None,
        q: str | None = None,
        instruction_type: str | None = None,
        only_open: bool = False,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> SectionsPage:
        try:
            filters = SectionFilter(
                quarter=quarter,
                dept=dept,
                level=level,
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
        return search_sections(conn, filters)

    return app


app = create_app()
