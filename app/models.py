"""Shared domain models for PipeBoard."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class ProviderType(StrEnum):
    """Supported CI/CD provider identifiers."""

    BITBUCKET = "bitbucket"
    GITHUB = "github"


class ProviderCapabilities(BaseModel):
    """Feature flags describing provider-specific behavior for UI and routes."""

    supports_live_logs: bool = True
    supports_secured_vars: bool = True
    supports_adhoc_vars: bool = True
    supports_native_rerun: bool = False
    supports_default_pipeline: bool = True


def make_repo_key(
    provider: ProviderType,
    slug: str,
    full_name: str = "",
) -> str:
    """Build a globally unique, provider-scoped repository key."""
    if provider == ProviderType.GITHUB:
        cleaned_full_name = full_name.strip()
        if not cleaned_full_name or "/" not in cleaned_full_name:
            raise ValueError(
                "GitHub repository keys require an owner-qualified full_name ('<owner>/<repo>')."
            )
        return f"{provider.value}:{cleaned_full_name}"
    return f"{provider.value}:{slug}"


class PipelineStatus(StrEnum):
    """Canonical pipeline and step statuses normalized across CI providers."""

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
    """Cached metadata for a repository from any configured CI provider."""

    provider: ProviderType = ProviderType.BITBUCKET
    repo_key: str = ""
    owner: str = ""
    slug: str
    uuid: str = ""
    name: str
    full_name: str = ""
    mainbranch: str = "main"
    web_url: str = ""
    pipelines_url: str = ""
    has_pipelines: bool | None = None
    pipelines_checked_at: str | None = None
    last_polled_at: str | None = None
    is_active_run: bool = False
    updated_at: str | None = None

    @model_validator(mode="after")
    def _populate_derived_fields(self) -> Repository:
        if not self.owner and "/" in self.full_name:
            self.owner = self.full_name.split("/", 1)[0]
        if not self.full_name and self.owner and self.slug:
            self.full_name = f"{self.owner}/{self.slug}"
        if not self.repo_key:
            self.repo_key = make_repo_key(self.provider, self.slug, self.full_name)
        if not self.pipelines_url and self.web_url:
            base = self.web_url.rstrip("/")
            suffix = "/actions" if self.provider == ProviderType.GITHUB else "/pipelines"
            self.pipelines_url = f"{base}{suffix}"
        return self

    def commit_url(self, commit_hash: str | None) -> str:
        """Build the provider-specific web URL for a commit hash."""
        if not self.web_url or not commit_hash:
            return ""
        base = self.web_url.rstrip("/")
        segment = "commit" if self.provider == ProviderType.GITHUB else "commits"
        return f"{base}/{segment}/{commit_hash}"


class PipelineRun(BaseModel):
    """Cached metadata for a single pipeline or workflow execution."""

    uuid: str
    provider: ProviderType = ProviderType.BITBUCKET
    repo_key: str = ""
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
    workflow_id: str | None = None
    workflow_name: str | None = None
    run_url: str | None = None
    commit_hash: str | None = None
    commit_message: str | None = None
    creator_name: str | None = None
    created_on: str | None = None
    completed_on: str | None = None
    duration_seconds: int | None = None
    target_json: str | None = None
    synced_at: str | None = None

    @model_validator(mode="after")
    def _populate_repo_key(self) -> PipelineRun:
        if not self.repo_key:
            if self.provider == ProviderType.GITHUB:
                raise ValueError(
                    "GitHub PipelineRun requires an explicit owner-qualified repo_key "
                    "(e.g. 'github:<owner>/<repo>')."
                )
            self.repo_key = make_repo_key(self.provider, self.repo_slug)
        return self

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
    """A single step (Bitbucket) or job (GitHub Actions) inside a pipeline run."""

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
    """A variable or input declared for a triggerable pipeline/workflow."""

    name: str
    default: str | None = None
    allowed_values: list[str] = Field(default_factory=list)
    input_type: Literal["string", "choice", "boolean", "environment", "number"] = "string"
    required: bool = False
    description: str | None = None


class CustomPipelineDef(BaseModel):
    """A triggerable custom pipeline (Bitbucket) or workflow_dispatch workflow (GitHub)."""

    name: str
    id: str = ""
    path: str | None = None
    variables: list[PipelineVariableDef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _default_id(self) -> CustomPipelineDef:
        if not self.id:
            self.id = self.name
        return self


class ParsedPipelinesYaml(BaseModel):
    """Structured result of parsing a repository's triggerable pipeline/workflow configs."""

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
    rate_limits: dict[str, str] = Field(default_factory=dict)
    last_error: str | None = None
    is_syncing: bool = False


class TriggerVariableInput(BaseModel):
    """A variable or workflow input submitted when triggering a pipeline."""

    key: str
    value: str = ""
    secured: bool = False


class TriggerPipelineRequest(BaseModel):
    """API payload for triggering a pipeline or workflow on a repository."""

    branch: str = Field(..., min_length=1)
    custom_pipeline: str | None = None
    workflow_name: str | None = None
    variables: list[TriggerVariableInput] = Field(default_factory=list)
