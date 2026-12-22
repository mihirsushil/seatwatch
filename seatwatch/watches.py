"""Database operations for user watches, email confirmation, and unsubscribe."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any

import psycopg

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InvalidEmailError(ValueError):
    """Raised when an email address fails validation."""


class SectionNotFoundError(LookupError):
    """Raised when a watch targets a quarter/enroll_code not cached in sections."""


@dataclass(frozen=True)
class WatchCreatedResult:
    """Result returned after creating or reactivating a watch."""

    watch_id: int
    email: str
    email_verified: bool
    verify_token: str | None
    unsubscribe_token: str
    quarter: str
    enroll_code: str
    course_id: str
    title: str
    section_code: str
    times: str


@dataclass(frozen=True)
class ConfirmEmailResult:
    """Result returned after confirming an email verification token."""

    email: str
    active_watch_count: int


@dataclass(frozen=True)
class UnsubscribeResult:
    """Result returned after deactivating a watch via unsubscribe token."""

    watch_id: int
    quarter: str
    enroll_code: str
    course_id: str


def normalize_email(raw_email: str) -> str:
    """Validate and normalize an email address for minimal-PII storage."""
    cleaned = raw_email.strip().lower()
    if len(cleaned) > 254 or not EMAIL_RE.match(cleaned):
        raise InvalidEmailError("Please enter a valid email address.")
    return cleaned


def create_watch(
    conn: psycopg.Connection[Any],
    *,
    email: str,
    quarter: str,
    enroll_code: str,
) -> WatchCreatedResult:
    """Create or reactivate a seat alert watch for a cached section."""
    normalized_email = normalize_email(email)
    cleaned_code = enroll_code.strip()

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT course_id, title, section_code, times
            FROM sections
            WHERE quarter = %s AND enroll_code = %s
            """,
            (quarter, cleaned_code),
        )
        section = cur.fetchone()
        if section is None:
            raise SectionNotFoundError(
                f"Section {cleaned_code} in quarter {quarter} was not found."
            )
        course_id = section["course_id"] if isinstance(section, dict) else section[0]
        title = section["title"] if isinstance(section, dict) else section[1]
        section_code = section["section_code"] if isinstance(section, dict) else section[2]
        times = section["times"] if isinstance(section, dict) else section[3]

        cur.execute(
            """
            SELECT id, email_verified, verify_token
            FROM users
            WHERE email = %s
            """,
            (normalized_email,),
        )
        user_row = cur.fetchone()

        if user_row is None:
            verify_token: str | None = secrets.token_urlsafe(24)
            cur.execute(
                """
                INSERT INTO users (email, email_verified, verify_token)
                VALUES (%s, FALSE, %s)
                RETURNING id, email_verified, verify_token
                """,
                (normalized_email, verify_token),
            )
            user_row = cur.fetchone()
            user_id = int(user_row["id"] if isinstance(user_row, dict) else user_row[0])
            email_verified = False
        else:
            user_id = int(user_row["id"] if isinstance(user_row, dict) else user_row[0])
            email_verified = bool(
                user_row["email_verified"] if isinstance(user_row, dict) else user_row[1]
            )
            existing_token = user_row["verify_token"] if isinstance(user_row, dict) else user_row[2]
            if not email_verified and not existing_token:
                verify_token = secrets.token_urlsafe(24)
                cur.execute(
                    "UPDATE users SET verify_token = %s WHERE id = %s",
                    (verify_token, user_id),
                )
            else:
                verify_token = None if email_verified else existing_token

        unsubscribe_token = secrets.token_urlsafe(24)
        cur.execute(
            """
            INSERT INTO watches (user_id, quarter, enroll_code, active, unsubscribe_token)
            VALUES (%s, %s, %s, TRUE, %s)
            ON CONFLICT (user_id, quarter, enroll_code) DO UPDATE SET
                active = TRUE,
                unsubscribe_token = EXCLUDED.unsubscribe_token
            RETURNING id, unsubscribe_token
            """,
            (user_id, quarter, cleaned_code, unsubscribe_token),
        )
        watch_row = cur.fetchone()
        watch_id = int(watch_row["id"] if isinstance(watch_row, dict) else watch_row[0])

    conn.commit()
    return WatchCreatedResult(
        watch_id=watch_id,
        email=normalized_email,
        email_verified=email_verified,
        verify_token=verify_token,
        unsubscribe_token=unsubscribe_token,
        quarter=quarter,
        enroll_code=cleaned_code,
        course_id=course_id,
        title=title,
        section_code=section_code,
        times=times,
    )


def confirm_email_token(conn: psycopg.Connection[Any], token: str) -> ConfirmEmailResult | None:
    """Confirm a user's email from their one-click verification token."""
    cleaned = token.strip()
    if not cleaned:
        return None

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE users
            SET email_verified = TRUE,
                verified_at = NOW(),
                verify_token = NULL
            WHERE verify_token = %s
            RETURNING id, email
            """,
            (cleaned,),
        )
        user_row = cur.fetchone()
        if user_row is None:
            conn.rollback()
            return None

        user_id = int(user_row["id"] if isinstance(user_row, dict) else user_row[0])
        email = user_row["email"] if isinstance(user_row, dict) else user_row[1]

        cur.execute(
            "SELECT COUNT(*) AS cnt FROM watches WHERE user_id = %s AND active = TRUE",
            (user_id,),
        )
        count_row = cur.fetchone()
        active_count = int(count_row["cnt"] if isinstance(count_row, dict) else count_row[0])

    conn.commit()
    return ConfirmEmailResult(email=email, active_watch_count=active_count)


def unsubscribe_by_token(conn: psycopg.Connection[Any], token: str) -> UnsubscribeResult | None:
    """Deactivate a watch from its one-click unsubscribe link."""
    cleaned = token.strip()
    if not cleaned:
        return None

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE watches w
            SET active = FALSE
            FROM sections s
            WHERE w.unsubscribe_token = %s
              AND s.quarter = w.quarter
              AND s.enroll_code = w.enroll_code
            RETURNING w.id, w.quarter, w.enroll_code, s.course_id
            """,
            (cleaned,),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                """
                UPDATE watches
                SET active = FALSE
                WHERE unsubscribe_token = %s
                RETURNING id, quarter, enroll_code
                """,
                (cleaned,),
            )
            fallback = cur.fetchone()
            if fallback is None:
                conn.rollback()
                return None
            watch_id = int(fallback["id"] if isinstance(fallback, dict) else fallback[0])
            quarter = fallback["quarter"] if isinstance(fallback, dict) else fallback[1]
            enroll_code = fallback["enroll_code"] if isinstance(fallback, dict) else fallback[2]
            course_id = f"Section {enroll_code}"
        else:
            watch_id = int(row["id"] if isinstance(row, dict) else row[0])
            quarter = row["quarter"] if isinstance(row, dict) else row[1]
            enroll_code = row["enroll_code"] if isinstance(row, dict) else row[2]
            course_id = row["course_id"] if isinstance(row, dict) else row[3]

    conn.commit()
    return UnsubscribeResult(
        watch_id=watch_id,
        quarter=quarter,
        enroll_code=enroll_code,
        course_id=course_id,
    )
