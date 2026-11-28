"""Application configuration loaded from environment variables and .env files."""

from __future__ import annotations

import base64
import re
from functools import cached_property
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings for PipeBoard."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    bitbucket_workspace: str = Field(..., description="Bitbucket Cloud workspace slug.")
    bitbucket_token: str = Field(
        ...,
        description="Workspace/Repository Access Token or App Password.",
    )
    bitbucket_auth_type: Literal["bearer", "basic"] = Field(
        default="bearer",
        description="Authentication scheme: 'bearer' or 'basic'.",
    )
    bitbucket_api_base: str = Field(
        default="https://api.bitbucket.org/2.0",
        description="Bitbucket Cloud REST API v2.0 base URL.",
    )

    poll_interval_active: int = Field(
        default=15,
        ge=5,
        description="Seconds between polls for repos with active builds.",
    )
    poll_interval_idle: int = Field(
        default=180,
        ge=15,
        description="Seconds between polls for idle repos and repo discovery.",
    )

    dashboard_username: str = Field(default="admin")
    dashboard_password: str = Field(default="")
    webhook_secret: str = Field(default="")
    read_only_mode: bool = Field(default=False)

    database_path: str = Field(default="/data/pipeboard.db")
    repo_filter_regex: str = Field(default=".*")
    log_level: str = Field(default="INFO")

    @field_validator("bitbucket_workspace", "bitbucket_token")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be empty")
        return stripped

    @field_validator("bitbucket_auth_type", mode="before")
    @classmethod
    def _normalize_auth_type(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("repo_filter_regex")
    @classmethod
    def _validate_regex(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"Invalid REPO_FILTER_REGEX: {exc}") from exc
        return value

    @field_validator("bitbucket_api_base")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @cached_property
    def compiled_repo_filter(self) -> re.Pattern[str]:
        """Compiled regular expression for filtering repository slugs."""
        return re.compile(self.repo_filter_regex)

    @property
    def auth_enabled(self) -> bool:
        """Whether HTTP Basic Auth is enabled for dashboard routes."""
        return bool(self.dashboard_password)

    def bitbucket_auth_header(self) -> str:
        """Return the formatted Authorization header for Bitbucket Cloud API requests."""
        if self.bitbucket_auth_type == "bearer":
            return f"Bearer {self.bitbucket_token}"
        if ":" in self.bitbucket_token:
            encoded = base64.b64encode(self.bitbucket_token.encode("utf-8")).decode("ascii")
            return f"Basic {encoded}"
        return f"Basic {self.bitbucket_token}"
