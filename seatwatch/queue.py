"""Redis job queue with reliable processing list, retries, and DLQ."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, Field
from redis import Redis


class SeatOpenJob(BaseModel):
    """Queue payload emitted when a watched section goes from <=0 to >0 open seats."""

    quarter: str
    enroll_code: str
    course_id: str
    title: str
    section_code: str
    times: str
    instructor: str
    previous_open_seats: int
    new_open_seats: int
    seat_detected_at: datetime
    attempt: int = Field(default=1, ge=1)


class AlertQueue(Protocol):
    """Abstract queue interface shared by the Poller and Notifier."""

    def enqueue(self, job: SeatOpenJob) -> None:
        """Push a seat-open job onto the queue."""

    def dequeue(self, *, timeout_seconds: int = 2) -> tuple[str, SeatOpenJob] | None:
        """Pop the next job, returning (raw_token, parsed_job) or None if empty."""

    def ack(self, raw_payload: str) -> None:
        """Acknowledge successful processing of a popped job."""

    def nack_or_retry(
        self, raw_payload: str, job: SeatOpenJob, *, max_attempts: int = 3
    ) -> str:
        """Requeue with incremented attempt or move to dead-letter queue."""


class RedisAlertQueue:
    """Reliable Redis list queue using BLMOVE/LMOVE into a processing list."""

    def __init__(
        self,
        redis_url: str,
        *,
        prefix: str = "seatwatch:alerts",
        client: Redis | None = None,
    ) -> None:
        self.queue_key = f"{prefix}:queue"
        self.processing_key = f"{prefix}:processing"
        self.dlq_key = f"{prefix}:dlq"
        self._client = client or Redis.from_url(redis_url, decode_responses=True)

    def close(self) -> None:
        self._client.close()

    def enqueue(self, job: SeatOpenJob) -> None:
        self._client.rpush(self.queue_key, job.model_dump_json())

    def dequeue(self, *, timeout_seconds: int = 2) -> tuple[str, SeatOpenJob] | None:
        if timeout_seconds > 0:
            raw = self._client.blmove(
                self.queue_key,
                self.processing_key,
                timeout_seconds,
                "LEFT",
                "RIGHT",
            )
        else:
            raw = self._client.lmove(
                self.queue_key,
                self.processing_key,
                "LEFT",
                "RIGHT",
            )
        if raw is None:
            return None
        return raw, SeatOpenJob.model_validate_json(raw)

    def ack(self, raw_payload: str) -> None:
        self._client.lrem(self.processing_key, 1, raw_payload)

    def nack_or_retry(
        self, raw_payload: str, job: SeatOpenJob, *, max_attempts: int = 3
    ) -> str:
        self._client.lrem(self.processing_key, 1, raw_payload)
        if job.attempt < max_attempts:
            next_job = job.model_copy(update={"attempt": job.attempt + 1})
            self._client.rpush(self.queue_key, next_job.model_dump_json())
            return "requeued"
        self._client.rpush(self.dlq_key, job.model_dump_json())
        return "dlq"

    def reclaim_processing(self) -> int:
        """Move any jobs left in processing back to the main queue on worker startup."""
        moved = 0
        while self._client.lmove(self.processing_key, self.queue_key, "RIGHT", "LEFT") is not None:
            moved += 1
        return moved

    def depths(self) -> dict[str, int]:
        """Return current queue, processing, and DLQ counts."""
        return {
            "queue": int(self._client.llen(self.queue_key)),
            "processing": int(self._client.llen(self.processing_key)),
            "dlq": int(self._client.llen(self.dlq_key)),
        }
