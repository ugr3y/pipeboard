"""Shared domain models for PipeBoard."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class PipelineStatus(StrEnum):
    """Canonical pipeline and step statuses normalized from Bitbucket API states."""

    SUCCESSFUL = "SUCCESSFUL"
    FAILED = "FAILED"
    ERROR = "ERROR"
    STOPPED = "STOPPED"
    IN_PROGRESS = "IN_PROGRESS"
    PENDING = "PENDING"
    PAUSED = "PAUSED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


ACTIVE_STATUSES: frozenset[PipelineStatus] = frozenset(
    {
        PipelineStatus.IN_PROGRESS,
        PipelineStatus.PENDING,
        PipelineStatus.PAUSED,
    }
)

FAILED_STATUSES: frozenset[PipelineStatus] = frozenset(
    {
        PipelineStatus.FAILED,
        PipelineStatus.ERROR,
    }
)


class Repository(BaseModel):
    """Cached metadata for a Bitbucket repository."""

    slug: str
    uuid: str = ""
    name: str
    full_name: str = ""
    mainbranch: str = "main"
    web_url: str = ""
    has_pipelines: bool | None = None
    pipelines_checked_at: str | None = None
    last_polled_at: str | None = None
    is_active_run: bool = False
    updated_at: str | None = None


class PipelineRun(BaseModel):
    """Cached metadata for a single Bitbucket pipeline execution."""

    uuid: str
    repo_slug: str
    build_number: int
    status: PipelineStatus = PipelineStatus.UNKNOWN
    raw_state: str = ""
    raw_result: str | None = None
    raw_stage: str | None = None
    ref_type: str | None = None
    ref_name: str | None = None
    selector_type: str | None = None
    selector_pattern: str | None = None
    commit_hash: str | None = None
    commit_message: str | None = None
    creator_name: str | None = None
    created_on: str | None = None
    completed_on: str | None = None
    duration_seconds: int | None = None
    target_json: str | None = None
    synced_at: str | None = None

    @property
    def short_commit(self) -> str:
        """Return the 7-character short commit hash."""
        return (self.commit_hash or "")[:7]

    @property
    def commit_subject(self) -> str:
        """Return the first line of the commit message."""
        if not self.commit_message:
            return ""
        return self.commit_message.strip().splitlines()[0]

    @property
    def is_active(self) -> bool:
        """Return True if this pipeline run is currently running or queued."""
        return self.status in ACTIVE_STATUSES

    @property
    def is_custom(self) -> bool:
        """Return True if this run targeted a custom pipeline."""
        return self.selector_type == "custom" and bool(self.selector_pattern)


class PipelineStep(BaseModel):
    """A single step inside a Bitbucket pipeline run."""

    uuid: str
    name: str
    status: PipelineStatus = PipelineStatus.UNKNOWN
    raw_state: str = ""
    raw_result: str | None = None
    duration_seconds: int | None = None
    started_on: str | None = None
    completed_on: str | None = None

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES


class PipelineVariableDef(BaseModel):
    """A variable declared inside a custom pipeline in bitbucket-pipelines.yml."""

    name: str
    default: str | None = None
    allowed_values: list[str] = Field(default_factory=list)


class CustomPipelineDef(BaseModel):
    """A custom pipeline definition extracted from bitbucket-pipelines.yml."""

    name: str
    variables: list[PipelineVariableDef] = Field(default_factory=list)


class ParsedPipelinesYaml(BaseModel):
    """Structured result of parsing a repository's bitbucket-pipelines.yml."""

    has_default: bool = False
    branches: list[str] = Field(default_factory=list)
    custom: list[CustomPipelineDef] = Field(default_factory=list)
    parse_error: str | None = None


class RepoDashboardItem(BaseModel):
    """Row view combining a repository with its most recent pipeline run."""

    repo: Repository
    latest_pipeline: PipelineRun | None = None


class DashboardSummary(BaseModel):
    """Aggregated workspace statistics displayed in the dashboard header."""

    total_repos: int = 0
    running: int = 0
    failed: int = 0
    successful: int = 0
    last_sync: str | None = None
    rate_limit_until: str | None = None
    last_error: str | None = None
    is_syncing: bool = False


class TriggerVariableInput(BaseModel):
    """A variable submitted when triggering a pipeline."""

    key: str
    value: str = ""
    secured: bool = False


class TriggerPipelineRequest(BaseModel):
    """API payload for triggering a pipeline on a repository."""

    branch: str = Field(..., min_length=1)
    custom_pipeline: str | None = None
    variables: list[TriggerVariableInput] = Field(default_factory=list)
