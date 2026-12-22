"""PostgreSQL connection pooling and SQL migration runner."""

from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def create_pool(database_url: str, *, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """Create a psycopg connection pool configured for dict-row queries."""
    return ConnectionPool(
        conninfo=database_url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=True,
    )


def apply_migrations(
    database_url: str,
    *,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Apply pending .sql migration files in lexical order and return their names."""
    target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
    migration_files = sorted(target_dir.glob("*.sql"))
    applied: list[str] = []

    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute("SELECT version FROM schema_migrations")
            existing = {row[0] for row in cur.fetchall()}
        conn.commit()

        for path in migration_files:
            if path.name in existing:
                continue
            sql = path.read_text(encoding="utf-8")
            with conn.cursor() as cur:
                cur.execute(sql)
                cur.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)",
                    (path.name,),
                )
            conn.commit()
            applied.append(path.name)

    return applied
