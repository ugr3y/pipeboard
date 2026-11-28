"""Application configuration loaded from environment variables and .env files."""

from __future__ import annotations

import base64
import re
from functools import cached_property
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.models import ProviderType


class Settings(BaseSettings):
    """Typed application settings for PipeBoard."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    bitbucket_workspace: str = Field(
        default="",
        description="Bitbucket Cloud workspace slug.",
    )
    bitbucket_token: str = Field(
        default="",
        description=(
            "Atlassian API Token as 'email:api_token' (basic) or "
            "Workspace Access Token (bearer, Premium)."
        ),
    )
    bitbucket_auth_type: Literal["bearer", "basic"] = Field(
        default="bearer",
        description=(
            "Auth scheme: 'basic' (Atlassian API Token) or 'bearer' (Workspace Access Token)."
        ),
    )
    bitbucket_api_base: str = Field(
        default="https://api.bitbucket.org/2.0",
        description="Bitbucket Cloud REST API v2.0 base URL.",
    )

    github_token: str = Field(
        default="",
        description="GitHub Fine-Grained or Classic Personal Access Token.",
    )
    github_owner: str = Field(
        default="",
        description="Optional GitHub org or user login to scope repository discovery.",
    )
    github_owner_type: Literal["auto", "org", "user"] = Field(
        default="auto",
        description="GitHub owner type: 'auto', 'org', or 'user'.",
    )
    github_api_base: str = Field(
        default="https://api.github.com",
        description="GitHub REST API base URL (override for GitHub Enterprise Server).",
    )
    github_webhook_secret: str = Field(
        default="",
        description="Optional HMAC secret for GitHub webhooks (falls back to WEBHOOK_SECRET).",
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

    @field_validator(
        "bitbucket_workspace",
        "bitbucket_token",
        "github_token",
        "github_owner",
        "webhook_secret",
        "github_webhook_secret",
    )
    @classmethod
    def _strip_whitespace(cls, value: str) -> str:
        return value.strip()

    @field_validator("bitbucket_auth_type", "github_owner_type", mode="before")
    @classmethod
    def _normalize_lower(cls, value: str) -> str:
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

    @field_validator("bitbucket_api_base", "github_api_base")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned:
            raise ValueError("API base URL must not be empty")
        return cleaned

    @model_validator(mode="after")
    def _validate_providers(self) -> Settings:
        if bool(self.bitbucket_workspace) != bool(self.bitbucket_token):
            raise ValueError(
                "Both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN must be set "
                "to enable Bitbucket Cloud."
            )
        if not self.bitbucket_enabled and not self.github_enabled:
            raise ValueError(
                "At least one CI provider must be configured: set "
                "BITBUCKET_WORKSPACE + BITBUCKET_TOKEN and/or GITHUB_TOKEN."
            )
        return self

    @cached_property
    def compiled_repo_filter(self) -> re.Pattern[str]:
        """Compiled regular expression for filtering repository slugs."""
        return re.compile(self.repo_filter_regex)

    @property
    def bitbucket_enabled(self) -> bool:
        """Whether Bitbucket Cloud Pipelines integration is configured."""
        return bool(self.bitbucket_workspace and self.bitbucket_token)

    @property
    def github_enabled(self) -> bool:
        """Whether GitHub Actions integration is configured."""
        return bool(self.github_token)

    @property
    def enabled_providers(self) -> list[ProviderType]:
        """Ordered list of enabled CI/CD providers."""
        providers: list[ProviderType] = []
        if self.bitbucket_enabled:
            providers.append(ProviderType.BITBUCKET)
        if self.github_enabled:
            providers.append(ProviderType.GITHUB)
        return providers

    @property
    def effective_github_webhook_secret(self) -> str:
        """Return GITHUB_WEBHOOK_SECRET if configured, else fall back to WEBHOOK_SECRET."""
        return self.github_webhook_secret or self.webhook_secret

    @property
    def auth_enabled(self) -> bool:
        """Whether HTTP Basic Auth is enabled for dashboard routes."""
        return bool(self.dashboard_password)

    def is_repo_in_scope(
        self,
        provider: ProviderType,
        slug: str,
        *,
        owner: str = "",
        full_name: str = "",
    ) -> bool:
        """Return whether a repository matches the configured provider and repository scope."""
        if provider not in self.enabled_providers:
            return False
        effective_owner = owner.strip()
        if not effective_owner and "/" in full_name:
            effective_owner = full_name.split("/", 1)[0].strip()
        if provider == ProviderType.GITHUB:
            if self.github_owner and effective_owner.lower() != self.github_owner.lower():
                return False
            return bool(
                self.compiled_repo_filter.search(slug)
                or (full_name and self.compiled_repo_filter.search(full_name))
            )
        return bool(
            effective_owner
            and effective_owner.lower() == self.bitbucket_workspace.lower()
            and self.compiled_repo_filter.search(slug)
        )

    def bitbucket_auth_header(self) -> str:
        """Return the formatted Authorization header for Bitbucket Cloud API requests."""
        if self.bitbucket_auth_type == "bearer":
            return f"Bearer {self.bitbucket_token}"
        if ":" in self.bitbucket_token:
            encoded = base64.b64encode(self.bitbucket_token.encode("utf-8")).decode("ascii")
            return f"Basic {encoded}"
        return f"Basic {self.bitbucket_token}"
