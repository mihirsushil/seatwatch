"""Environment configuration loader for SeatWatch."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field, SecretStr

DEFAULT_UCSB_BASE_URL = "https://api.ucsb.edu/academics/curriculums"
PLACEHOLDER_API_KEY = "your_ucsb_api_key_here"


class ConfigError(RuntimeError):
    """Raised when required environment configuration is missing or invalid."""


class Settings(BaseModel):
    """Application settings loaded from environment variables."""

    ucsb_api_key: SecretStr
    ucsb_base_url: str = Field(default=DEFAULT_UCSB_BASE_URL)
    ucsb_default_quarter: str = Field(default="20271")
    ucsb_timeout_seconds: float = Field(default=15.0, gt=0)


def validate_quarter(quarter: str) -> str:
    """Validate UCSB YYYYQ quarter code (1=Winter, 2=Spring, 3=Summer, 4=Fall)."""
    cleaned = quarter.strip()
    if len(cleaned) != 5 or not cleaned.isdigit() or cleaned[4] not in {"1", "2", "3", "4"}:
        raise ConfigError(
            f"Invalid quarter {quarter!r}: expected 5-digit YYYYQ "
            "(1=Winter, 2=Spring, 3=Summer, 4=Fall)."
        )
    return cleaned


def load_settings(env_path: Path | None = None) -> Settings:
    """Load SeatWatch settings from process env and an optional .env file."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    raw_key = os.getenv("UCSB_API_KEY", "").strip()
    if not raw_key or raw_key == PLACEHOLDER_API_KEY:
        raise ConfigError(
            "UCSB_API_KEY is missing. Copy .env.example to .env and set your "
            "key from https://developer.ucsb.edu/."
        )

    base_url = os.getenv("UCSB_BASE_URL", DEFAULT_UCSB_BASE_URL).strip().rstrip("/")
    default_quarter = validate_quarter(os.getenv("UCSB_DEFAULT_QUARTER", "20271"))

    raw_timeout = os.getenv("UCSB_TIMEOUT_SECONDS", "15.0").strip()
    try:
        timeout_seconds = float(raw_timeout)
    except ValueError as exc:
        raise ConfigError(f"Invalid UCSB_TIMEOUT_SECONDS value: {raw_timeout!r}") from exc

    return Settings(
        ucsb_api_key=SecretStr(raw_key),
        ucsb_base_url=base_url,
        ucsb_default_quarter=default_quarter,
        ucsb_timeout_seconds=timeout_seconds,
    )
