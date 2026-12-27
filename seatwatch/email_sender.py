"""Email templates and transactional delivery backends for SeatWatch."""

from __future__ import annotations

import html
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import httpx

from seatwatch.config import Settings

GOLD_REGISTRATION_URL = "https://my.sa.ucsb.edu/gold/"


class EmailSendError(RuntimeError):
    """Raised when sending an email fails."""


@dataclass(frozen=True)
class EmailMessage:
    """Rendered outgoing email."""

    to: str
    subject: str
    html: str
    text: str


class EmailSender(Protocol):
    """Protocol for transactional email delivery implementations."""

    def send(self, message: EmailMessage) -> str | None:
        """Deliver an email and return a provider message id if available."""


class ResendEmailSender:
    """Send emails via the Resend REST API."""

    def __init__(
        self,
        api_key: str,
        *,
        from_address: str,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        self._from_address = from_address
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url="https://api.resend.com",
            timeout=10.0,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def send(self, message: EmailMessage) -> str | None:
        try:
            response = self._client.post(
                "/emails",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={
                    "from": self._from_address,
                    "to": [message.to],
                    "subject": message.subject,
                    "html": message.html,
                    "text": message.text,
                },
            )
        except httpx.HTTPError as exc:
            raise EmailSendError(f"Network error calling Resend: {exc}") from exc

        if response.status_code >= 400:
            raise EmailSendError(
                f"Resend returned HTTP {response.status_code}: {response.text[:300]}"
            )
        data = response.json()
        msg_id = data.get("id")
        return str(msg_id) if msg_id is not None else None


class FileOutboxEmailSender:
    """Append emails as JSONL locally when no live email API key is configured."""

    def __init__(self, outbox_path: Path, *, from_address: str) -> None:
        self.outbox_path = outbox_path
        self.from_address = from_address

    def send(self, message: EmailMessage) -> str | None:
        self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
        sent_at = datetime.now(UTC).isoformat()
        record = {
            "sent_at": sent_at,
            "from": self.from_address,
            "to": message.to,
            "subject": message.subject,
            "text": message.text,
            "html": message.html,
        }
        with self.outbox_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        return f"local-{sent_at}"


class MemoryEmailSender:
    """In-memory email collector for unit and integration tests."""

    def __init__(self, *, fail_recipients: set[str] | None = None) -> None:
        self.sent: list[EmailMessage] = []
        self.fail_recipients = fail_recipients or set()

    def send(self, message: EmailMessage) -> str | None:
        if message.to in self.fail_recipients:
            raise EmailSendError(f"Simulated failure delivering to {message.to}")
        self.sent.append(message)
        return f"mem-{len(self.sent)}"


def build_email_sender(settings: Settings) -> EmailSender:
    """Select Resend if RESEND_API_KEY is configured, otherwise local JSONL outbox."""
    if settings.resend_api_key is not None:
        return ResendEmailSender(
            settings.resend_api_key.get_secret_value(),
            from_address=settings.email_from,
        )
    return FileOutboxEmailSender(settings.outbox_path, from_address=settings.email_from)


def build_verification_email(
    *,
    to_email: str,
    confirm_url: str,
    course_id: str,
    enroll_code: str,
) -> EmailMessage:
    """Render the one-click email confirmation message."""
    safe_course = html.escape(course_id)
    safe_code = html.escape(enroll_code)
    safe_url = html.escape(confirm_url, quote=True)
    subject = f"Confirm SeatWatch alerts for {course_id} ({enroll_code})"
    text = (
        f"You asked SeatWatch to alert you if a seat opens in {course_id} "
        f"(enroll code {enroll_code}).\n\n"
        f"Confirm your email with one click:\n{confirm_url}\n\n"
        "If you did not request this, you can ignore this message."
    )
    html_body = (
        "<p>You asked SeatWatch to alert you if a seat opens in "
        f"<strong>{safe_course}</strong> (enroll code <code>{safe_code}</code>).</p>"
        f'<p><a href="{safe_url}">Confirm email &amp; activate seat alerts</a></p>'
        "<p><small>Unofficial UCSB student tool — not affiliated with UCSB or GOLD.</small></p>"
    )
    return EmailMessage(to=to_email, subject=subject, html=html_body, text=text)


def build_seat_alert_email(
    *,
    to_email: str,
    course_id: str,
    title: str,
    section_code: str,
    enroll_code: str,
    times: str,
    instructor: str,
    open_seats: int,
    unsubscribe_url: str,
    gold_url: str = GOLD_REGISTRATION_URL,
) -> EmailMessage:
    """Render the seat-opened notification email with GOLD and unsubscribe links."""
    seat_word = "seat" if open_seats == 1 else "seats"
    verb = "is" if open_seats == 1 else "are"
    subject = f"SeatWatch: {open_seats} {seat_word} open in {course_id} ({enroll_code})"
    text = (
        f"{open_seats} {seat_word} {verb} open now in {course_id} — {title}\n"
        f"Section: {section_code} (Enroll code: {enroll_code})\n"
        f"Time: {times}\n"
        f"Instructor: {instructor}\n\n"
        f"Register on UCSB GOLD:\n{gold_url}\n\n"
        f"Unsubscribe from alerts for this section:\n{unsubscribe_url}\n"
    )
    html_body = (
        f"<h2>{open_seats} {seat_word} open in {html.escape(course_id)}</h2>"
        f"<p><strong>{html.escape(title)}</strong><br>"
        f"Section {html.escape(section_code)} &middot; Enroll code "
        f"<code>{html.escape(enroll_code)}</code><br>"
        f"{html.escape(times)} &middot; {html.escape(instructor)}</p>"
        f'<p><a href="{html.escape(gold_url, quote=True)}">Open UCSB GOLD to register</a></p>'
        f'<p><small>Others may also be watching this section. '
        f'<a href="{html.escape(unsubscribe_url, quote=True)}">Unsubscribe from this watch</a>'
        "</small></p>"
    )
    return EmailMessage(to=to_email, subject=subject, html=html_body, text=text)
