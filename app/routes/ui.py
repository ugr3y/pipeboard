"""HTML and HTMX partial routes for the PipeBoard web UI."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from app.config import Settings
from app.database import Database
from app.models import PipelineStep
from app.poller import PipelinePoller
from app.providers.base import ProviderAPIError
from app.routes._helpers import resolve_repo_and_provider
from app.security import require_dashboard_auth, require_writable
from app.templating import templates

router = APIRouter(tags=["ui"], dependencies=[Depends(require_dashboard_auth)])


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default="all"),
    branch: str = Query(default=""),
    provider: str = Query(default="all"),
) -> HTMLResponse:
    """Render the main PipeBoard dashboard shell."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db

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
            "workspace": settings.bitbucket_workspace,
            "github_owner": settings.github_owner,
            "enabled_providers": [p.value for p in settings.enabled_providers],
            "read_only": settings.read_only_mode,
            "items": items,
            "summary": summary,
            "branches": branches,
            "filter_q": q,
            "filter_status": status,
            "filter_branch": branch,
            "filter_provider": provider,
        },
    )


@router.get("/partials/pipelines", response_class=HTMLResponse)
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

    items, summary = await asyncio.gather(
        db.get_dashboard_items(
            search=q,
            status=status,
            branch=branch,
            provider=provider,
            settings=settings,
        ),
        db.get_dashboard_summary(settings=settings),
    )

    return templates.TemplateResponse(
        request=request,
        name="partials/pipeline_rows.html",
        context={
            "items": items,
            "summary": summary,
            "enabled_providers": [p.value for p in settings.enabled_providers],
            "read_only": settings.read_only_mode,
            "include_oob": True,
            "filter_q": q,
            "filter_status": status,
            "filter_branch": branch,
            "filter_provider": provider,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/trigger-modal",
    response_class=HTMLResponse,
    dependencies=[Depends(require_writable)],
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
    try:
        branches = await provider.list_branches(repo)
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

    parsed_yaml, yaml_error = await provider.get_trigger_metadata(repo, default_branch)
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
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/trigger-vars",
    response_class=HTMLResponse,
    dependencies=[Depends(require_writable)],
)
async def trigger_vars_partial(
    repo_key: str,
    request: Request,
    branch: str = Query(...),
    custom_pipeline: str = Query(default=""),
) -> HTMLResponse:
    """Re-parse pipeline/workflow configs when the user changes branches inside the modal."""
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)
    parsed_yaml, yaml_error = await provider.get_trigger_metadata(repo, branch)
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
        },
    )


@router.get("/partials/repos/{repo_key:path}/logs-modal", response_class=HTMLResponse)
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
    if not runs:
        await poller.refresh_repo(repo.repo_key)
        runs = await db.get_recent_pipelines(repo.repo_key, limit=5)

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
            "selected_run": selected_run,
            "steps": steps,
            "steps_error": steps_error,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/pipelines/{pipeline_uuid}/steps/{step_uuid}/log",
    response_class=HTMLResponse,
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
            "active": active,
            "log_text": log_text,
            "log_error": log_error,
        },
    )


@router.get(
    "/partials/repos/{repo_key:path}/pipelines/{pipeline_uuid}/steps",
    response_class=HTMLResponse,
)
async def logs_steps_partial(
    repo_key: str,
    pipeline_uuid: str,
    request: Request,
) -> HTMLResponse:
    """Render the step/job list panel when switching between recent builds in the logs drawer."""
    db: Database = request.app.state.db
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)

    selected_run = await db.get_pipeline(repo.repo_key, pipeline_uuid)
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
            "steps_error": steps_error,
        },
    )
