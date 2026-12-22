"""Environment configuration loader for SeatWatch."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field, SecretStr

DEFAULT_UCSB_BASE_URL = "https://api.ucsb.edu/academics/curriculums"
DEFAULT_DATABASE_URL = "postgresql://seatwatch:seatwatch@localhost:5432/seatwatch"
DEFAULT_CORS_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")
PLACEHOLDER_API_KEY = "your_ucsb_api_key_here"


class ConfigError(RuntimeError):
    """Raised when required environment configuration is missing or invalid."""


class Settings(BaseModel):
    """Application settings loaded from environment variables."""

    ucsb_api_key: SecretStr | None = None
    ucsb_base_url: str = Field(default=DEFAULT_UCSB_BASE_URL)
    ucsb_default_quarter: str = Field(default="20271")
    ucsb_timeout_seconds: float = Field(default=15.0, gt=0)
    database_url: SecretStr = Field(default=SecretStr(DEFAULT_DATABASE_URL))
    cors_origins: list[str] = Field(default_factory=lambda: list(DEFAULT_CORS_ORIGINS))

    def require_ucsb_api_key(self) -> str:
        """Return the configured UCSB API key or raise ConfigError if missing."""
        if self.ucsb_api_key is None:
            raise ConfigError(
                "UCSB_API_KEY is missing. Copy .env.example to .env and set your "
                "key from https://developer.ucsb.edu/."
            )
        return self.ucsb_api_key.get_secret_value()


def validate_quarter(quarter: str) -> str:
    """Validate UCSB YYYYQ quarter code (1=Winter, 2=Spring, 3=Summer, 4=Fall)."""
    cleaned = quarter.strip()
    if len(cleaned) != 5 or not cleaned.isdigit() or cleaned[4] not in {"1", "2", "3", "4"}:
        raise ConfigError(
            f"Invalid quarter {quarter!r}: expected 5-digit YYYYQ "
            "(1=Winter, 2=Spring, 3=Summer, 4=Fall)."
        )
    return cleaned


def load_settings(
    env_path: Path | None = None,
    *,
    require_ucsb_key: bool = True,
) -> Settings:
    """Load SeatWatch settings from process env and an optional .env file."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=True)
    else:
        load_dotenv(override=False)

    raw_key = os.getenv("UCSB_API_KEY", "").strip()
    has_valid_key = bool(raw_key and raw_key != PLACEHOLDER_API_KEY)
    if require_ucsb_key and not has_valid_key:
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

    database_url = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL).strip() or DEFAULT_DATABASE_URL
    raw_origins = os.getenv("CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS))
    cors_origins = [origin.strip() for origin in raw_origins.split(",") if origin.strip()]

    return Settings(
        ucsb_api_key=SecretStr(raw_key) if has_valid_key else None,
        ucsb_base_url=base_url,
        ucsb_default_quarter=default_quarter,
        ucsb_timeout_seconds=timeout_seconds,
        database_url=SecretStr(database_url),
        cors_origins=cors_origins or list(DEFAULT_CORS_ORIGINS),
    )
