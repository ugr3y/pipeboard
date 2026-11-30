"""HTML and HTMX partial routes for the PipeBoard web UI."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import Settings
from app.database import Database
from app.models import ParsedPipelinesYaml, PipelineStep, ProviderType, Repository
from app.poller import PipelinePoller
from app.providers.base import (
    CIProvider,
    ProviderAPIError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from app.routes._helpers import resolve_repo_and_provider
from app.security import require_configured, require_dashboard_auth, require_writable
from app.templating import templates

router = APIRouter(tags=["ui"], dependencies=[Depends(require_dashboard_auth)])


def _provider_context(request: Request) -> dict[str, Any]:
    """Shared template context describing configured providers and their capabilities."""
    settings: Settings = request.app.state.settings
    providers: dict[ProviderType, CIProvider] = request.app.state.providers
    enabled = [p.value for p in settings.enabled_providers]
    return {
        "workspace": settings.bitbucket_workspace,
        "github_owner": settings.github_owner,
        "enabled_providers": enabled,
        "multi_provider": len(enabled) > 1,
        "provider_capabilities": {
            ptype.value: provider.capabilities for ptype, provider in providers.items()
        },
        "read_only": settings.read_only_mode,
    }


# GitHub publishes job logs a few seconds after a job completes; keep waiting this long.
_LOG_PUBLISH_GRACE_SECONDS = 90


def _step_log_wait_reason(step: PipelineStep | None) -> str | None:
    """Why a provider without live logs may still publish this step's log.

    Returns ``"running"`` while the job is active, ``"publishing"`` within the grace period
    after it completes, or ``None`` when no log is expected any more.
    """
    if step is None:
        return None
    if step.is_active:
        return "running"
    completed = _parse_iso(step.completed_on)
    if completed is None:
        return None
    if (datetime.now(UTC) - completed).total_seconds() < _LOG_PUBLISH_GRACE_SECONDS:
        return "publishing"
    return None


def _log_poll_step_uuids(provider: CIProvider, steps: list[PipelineStep]) -> set[str]:
    """Step/job UUIDs whose log viewer should open in auto-refresh mode."""
    if provider.capabilities.supports_live_logs:
        return {s.uuid for s in steps if s.is_active}
    return {s.uuid for s in steps if _step_log_wait_reason(s) is not None}


async def _job_log_wait_state(
    provider: CIProvider,
    repo: Repository,
    pipeline_uuid: str,
    step_uuid: str,
) -> tuple[str | None, str | None]:
    """Return ``(wait_reason, error)`` for an empty job log.

    Any provider error (rate limit, missing run, bad credentials) stops polling and is
    surfaced to the user rather than shown as a job that is still running.
    """
    try:
        steps = await provider.list_steps(repo, pipeline_uuid)
    except ProviderAPIError as exc:
        return None, exc.message
    step = next((s for s in steps if s.uuid == step_uuid), None)
    return _step_log_wait_reason(step), None


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _normalize_provider_filter(request: Request, provider: str) -> str:
    """Return a valid provider filter value (``all`` or an enabled provider name)."""
    settings: Settings = request.app.state.settings
    value = (provider or "all").strip().lower()
    if value in {p.value for p in settings.enabled_providers}:
        return value
    return "all"


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default="all"),
    branch: str = Query(default=""),
    provider: str = Query(default="all"),
) -> Response:
    """Render the main PipeBoard dashboard shell (or send Setup Mode to /setup)."""
    settings: Settings = request.app.state.settings
    if not settings.is_configured:
        return RedirectResponse("/setup", status_code=303)
    db: Database = request.app.state.db
    provider = _normalize_provider_filter(request, provider)

    items, summary, branches = await asyncio.gather(
        db.get_dashboard_items(
            search=q,
            status=status,
            branch=branch,
            provider=provider,
            settings=settings,
        ),
        db.get_dashboard_summary(settings=settings),
        db.get_distinct_branches(provider=provider, settings=settings),
    )

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            **_provider_context(request),
            "items": items,
            "summary": summary,
            "branches": branches,
            "filter_q": q,
            "filter_status": status,
            "filter_branch": branch,
            "filter_provider": provider,
        },
    )


@router.get(
    "/partials/pipelines",
    response_class=HTMLResponse,
    dependencies=[Depends(require_configured)],
)
async def pipelines_partial(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default="all"),
    branch: str = Query(default=""),
    provider: str = Query(default="all"),
) -> HTMLResponse:
    """Render auto-refreshing table rows plus OOB header counters."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    provider = _normalize_provider_filter(request, provider)

    items, summary, branches = await asyncio.gather(
        db.get_dashboard_items(
            search=q,
            status=status,
            branch=branch,
            provider=provider,
            settings=settings,
        ),
        db.get_dashboard_summary(settings=settings),
        db.get_distinct_branches(provider=provider, settings=settings),
    )

    return templates.TemplateResponse(
        request=request,
        name="partials/pipeline_rows.html",
        context={
            **_provider_context(request),
            "items": items,
            "summary": summary,
            "branches": branches,
            "include_oob": True,
            "filter_q": q,
            "filter_status": status,
            "filter_branch": branch,
            "filter_provider": provider,
        },
    )



def _trigger_config_noun(provider: CIProvider) -> str:
    return "workflows" if provider.provider_type == ProviderType.GITHUB else "pipelines"


@router.get(
    "/partials/repos/{repo_key:path}/trigger-modal",
    response_class=HTMLResponse,
    dependencies=[Depends(require_configured), Depends(require_writable)],
)
async def trigger_modal(
    repo_key: str,
    request: Request,
    branch: str | None = Query(default=None),
    custom_pipeline: str | None = Query(default=None),
) -> HTMLResponse:
    """Render the interactive Trigger Pipeline / Workflow modal with branches and inputs."""
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key, require_in_db=True)

    branch_error: str | None = None
    branch_rate_limited = False
    try:
        branches = await provider.list_branches(repo)
    except ProviderRateLimitError as exc:
        branches = []
        branch_error = exc.message
        branch_rate_limited = True
    except ProviderAPIError as exc:
        branches = []
        branch_error = exc.message

    default_branch = branch or repo.mainbranch or "main"
    if branches:
        if default_branch not in branches:
            if "main" in branches:
                default_branch = "main"
            elif "master" in branches:
                default_branch = "master"
            else:
                default_branch = branches[0]
    else:
        branches = [default_branch]

    metadata_unavailable = False
    if branch_rate_limited:
        # The branch banner already shows the rate-limit message; keep this one short.
        parsed_yaml = ParsedPipelinesYaml(
            has_default=provider.capabilities.supports_default_pipeline
        )
        yaml_error: str | None = (
            f"Skipped loading {_trigger_config_noun(provider)} while rate limited."
        )
        metadata_unavailable = True
    else:
        try:
            parsed_yaml, yaml_error = await provider.get_trigger_metadata(repo, default_branch)
        except ProviderAPIError as exc:
            parsed_yaml = ParsedPipelinesYaml(
                has_default=provider.capabilities.supports_default_pipeline
            )
            yaml_error = exc.message
            metadata_unavailable = True
    custom_vars_map = {
        c.id: [v.model_dump() for v in c.variables]
        for c in parsed_yaml.custom
    }

    return templates.TemplateResponse(
        request=request,
        name="partials/trigger_modal.html",
        context={
            "repo": repo,
            "capabilities": provider.capabilities,
            "provider_display_name": provider.display_name,
            "branches": branches,
            "selected_branch": default_branch,
            "selected_custom": custom_pipeline or "",
            "parsed_yaml": parsed_yaml,
            "custom_vars_json": custom_vars_map,
            "branch_error": branch_error,
            "yaml_error": yaml_error,
            "metadata_unavailable": metadata_unavailable,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/trigger-vars",
    response_class=HTMLResponse,
    dependencies=[Depends(require_configured), Depends(require_writable)],
)
async def trigger_vars_partial(
    repo_key: str,
    request: Request,
    branch: str = Query(...),
    custom_pipeline: str = Query(default=""),
) -> HTMLResponse:
    """Re-parse pipeline/workflow configs when the user changes branches inside the modal."""
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)
    metadata_unavailable = False
    try:
        parsed_yaml, yaml_error = await provider.get_trigger_metadata(repo, branch)
    except ProviderAPIError as exc:
        parsed_yaml = ParsedPipelinesYaml(
            has_default=provider.capabilities.supports_default_pipeline
        )
        yaml_error = exc.message
        metadata_unavailable = True
    custom_vars_map = {
        c.id: [v.model_dump() for v in c.variables]
        for c in parsed_yaml.custom
    }

    return templates.TemplateResponse(
        request=request,
        name="partials/trigger_vars.html",
        context={
            "repo": repo,
            "capabilities": provider.capabilities,
            "provider_display_name": provider.display_name,
            "parsed_yaml": parsed_yaml,
            "selected_custom": custom_pipeline,
            "custom_vars_json": custom_vars_map,
            "yaml_error": yaml_error,
            "metadata_unavailable": metadata_unavailable,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/logs-modal",
    response_class=HTMLResponse,
    dependencies=[Depends(require_configured)],
)
async def logs_modal(
    repo_key: str,
    request: Request,
    pipeline_uuid: str | None = Query(default=None),
) -> HTMLResponse:
    """Render the build details & step/job logs drawer for a repository."""
    db: Database = request.app.state.db
    poller: PipelinePoller = request.app.state.poller

    repo, provider, _ = await resolve_repo_and_provider(request, repo_key, require_in_db=True)

    runs = await db.get_recent_pipelines(repo.repo_key, limit=5)
    runs_error: str | None = None
    if not runs and repo.has_pipelines is not False:
        try:
            runs = await poller.fetch_recent_pipelines_readonly(repo, limit=5)
        except ProviderNotFoundError as exc:
            runs = []
            # Bitbucket answers 404 when Pipelines is disabled: a genuine empty state. On
            # GitHub a 404 means the repo moved/was deleted or the token lost Actions access,
            # so surface it instead of claiming there are no runs.
            runs_error = None if repo.provider == ProviderType.BITBUCKET else exc.message
        except ProviderAPIError as exc:
            runs = []
            runs_error = exc.message

    selected_run = None
    if pipeline_uuid:
        selected_run = next((r for r in runs if r.uuid == pipeline_uuid), None)
    if selected_run is None and runs:
        selected_run = runs[0]

    steps: list[PipelineStep] = []
    steps_error: str | None = None
    if selected_run is not None:
        try:
            steps = await provider.list_steps(repo, selected_run.uuid)
        except ProviderAPIError as exc:
            steps_error = exc.message

    return templates.TemplateResponse(
        request=request,
        name="partials/logs_modal.html",
        context={
            "repo": repo,
            "capabilities": provider.capabilities,
            "provider_display_name": provider.display_name,
            "runs": runs,
            "runs_error": runs_error,
            "selected_run": selected_run,
            "steps": steps,
            "poll_steps": _log_poll_step_uuids(provider, steps),
            "steps_error": steps_error,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/pipelines/{pipeline_uuid}/steps/{step_uuid}/log",
    response_class=HTMLResponse,
    dependencies=[Depends(require_configured)],
)
async def step_log_partial(
    repo_key: str,
    pipeline_uuid: str,
    step_uuid: str,
    request: Request,
    step_name: str = Query(default="Step Log"),
    active: bool = Query(default=False),
) -> HTMLResponse:
    """Render the raw monospace log viewer for a single pipeline step or GitHub job."""
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)
    log_error: str | None = None
    log_text = ""

    try:
        log_text = await provider.get_step_log(repo, pipeline_uuid, step_uuid)
    except ProviderAPIError as exc:
        log_error = exc.message

    # Providers without live logs (GitHub Actions) only publish job logs once the job
    # finishes: keep polling while the log is still empty, then stop once it arrives.
    supports_live = provider.capabilities.supports_live_logs
    live_tail = active and supports_live
    wait_reason: str | None = None
    if active and not supports_live and not log_text and not log_error:
        wait_reason, log_error = await _job_log_wait_state(
            provider, repo, pipeline_uuid, step_uuid
        )
    awaiting_log = wait_reason is not None

    return templates.TemplateResponse(
        request=request,
        name="partials/step_log.html",
        context={
            "repo": repo,
            "repo_slug": repo.slug,
            "repo_key": repo.repo_key,
            "capabilities": provider.capabilities,
            "pipeline_uuid": pipeline_uuid,
            "step_uuid": step_uuid,
            "step_name": step_name,
            "active": live_tail or awaiting_log,
            "live_tail": live_tail,
            "awaiting_log": awaiting_log,
            "wait_reason": wait_reason,
            "log_text": log_text,
            "log_error": log_error,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/pipelines/{pipeline_uuid}/steps",
    response_class=HTMLResponse,
    dependencies=[Depends(require_configured)],
)
async def logs_steps_partial(
    repo_key: str,
    pipeline_uuid: str,
    request: Request,
) -> HTMLResponse:
    """Render the step/job list panel when switching between recent builds in the logs drawer."""
    db: Database = request.app.state.db
    poller: PipelinePoller = request.app.state.poller
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)

    selected_run = await db.get_pipeline(repo.repo_key, pipeline_uuid)
    if selected_run is None:
        # Only runs this worker showed in the read-only drawer fallback are eligible; unknown
        # run IDs render without a summary strip instead of costing an upstream listing.
        selected_run = await poller.get_readonly_run(repo, pipeline_uuid)
    steps: list[PipelineStep] = []
    steps_error: str | None = None
    try:
        steps = await provider.list_steps(repo, pipeline_uuid)
    except ProviderAPIError as exc:
        steps_error = exc.message

    return templates.TemplateResponse(
        request=request,
        name="partials/logs_steps.html",
        context={
            "repo": repo,
            "repo_slug": repo.slug,
            "repo_key": repo.repo_key,
            "capabilities": provider.capabilities,
            "selected_run": selected_run,
            "pipeline_uuid": pipeline_uuid,
            "steps": steps,
            "poll_steps": _log_poll_step_uuids(provider, steps),
            "steps_error": steps_error,
            "include_oob": True,
        },
    )
