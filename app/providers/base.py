"""Base protocol, shared exceptions, and utilities for CI/CD providers."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

from app.models import (
    ParsedPipelinesYaml,
    PipelineRun,
    PipelineStep,
    ProviderCapabilities,
    ProviderType,
    Repository,
    TriggerPipelineRequest,
)

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from terminal log output."""
    return ANSI_ESCAPE_RE.sub("", text)


class ProviderAPIError(Exception):
    """Base error raised when an upstream CI/CD provider API returns an unexpected response."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after: float | None = None,
        provider: ProviderType | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after
        self.provider = provider


class ProviderRateLimitError(ProviderAPIError):
    """Raised when an upstream provider enforces API rate limits after retries are exhausted."""


class ProviderNotFoundError(ProviderAPIError):
    """Raised when a requested upstream provider resource returns HTTP 404."""


@runtime_checkable
class CIProvider(Protocol):
    """Unified async interface implemented by every PipeBoard CI/CD provider."""

    provider_type: ProviderType
    display_name: str
    capabilities: ProviderCapabilities
    on_rate_limit: Callable[[float], Awaitable[None]] | None

    async def aclose(self) -> None:
        """Close underlying network resources."""
        ...

    async def list_repositories(self) -> list[Repository]:
        """Discover all repositories visible to this provider matching the configured filter."""
        ...

    async def probe_has_pipelines(self, repo: Repository) -> bool:
        """Return True if the repository has CI pipelines/workflows configured."""
        ...

    async def list_pipelines(self, repo: Repository, limit: int = 10) -> list[PipelineRun]:
        """Fetch the most recent pipeline/workflow runs for a repository."""
        ...

    async def list_branches(self, repo: Repository) -> list[str]:
        """List branch names available for triggering pipelines on a repository."""
        ...

    async def get_trigger_metadata(
        self,
        repo: Repository,
        branch: str,
    ) -> tuple[ParsedPipelinesYaml, str | None]:
        """Load triggerable pipelines/workflows and their input variables for a branch."""
        ...

    async def trigger_pipeline(
        self,
        repo: Repository,
        request: TriggerPipelineRequest,
    ) -> PipelineRun | None:
        """Trigger a pipeline/workflow run.

        Returns the newly created PipelineRun when the provider returns it synchronously
        (e.g., Bitbucket Cloud), or None when dispatch is asynchronous (e.g., GitHub Actions 204).
        """
        ...

    async def rerun_pipeline(
        self,
        repo: Repository,
        target_run: PipelineRun | None,
    ) -> PipelineRun | None:
        """Re-run a previous pipeline execution (or default branch if no prior run exists)."""
        ...

    async def list_steps(self, repo: Repository, pipeline_uuid: str) -> list[PipelineStep]:
        """List steps (or jobs) belonging to a pipeline/workflow run."""
        ...

    async def get_step_log(
        self,
        repo: Repository,
        pipeline_uuid: str,
        step_uuid: str,
        max_bytes: int = 512_000,
    ) -> str:
        """Fetch ANSI-stripped terminal log output for a single step/job."""
        ...
