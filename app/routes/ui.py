"""HTML and HTMX partial routes for the PipeBoard web UI."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app.bitbucket_client import BitbucketAPIError, BitbucketClient
from app.config import Settings
from app.database import Database
from app.models import ParsedPipelinesYaml, PipelineStep
from app.poller import PipelinePoller
from app.security import require_dashboard_auth, require_writable
from app.templating import templates
from app.yaml_parser import parse_bitbucket_pipelines_yaml

router = APIRouter(tags=["ui"], dependencies=[Depends(require_dashboard_auth)])


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default="all"),
    branch: str = Query(default=""),
) -> HTMLResponse:
    """Render the main PipeBoard dashboard shell."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db

    items, summary, branches = await asyncio.gather(
        db.get_dashboard_items(search=q, status=status, branch=branch),
        db.get_dashboard_summary(),
        db.get_distinct_branches(),
    )

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "workspace": settings.bitbucket_workspace,
            "read_only": settings.read_only_mode,
            "items": items,
            "summary": summary,
            "branches": branches,
            "filter_q": q,
            "filter_status": status,
            "filter_branch": branch,
        },
    )


@router.get("/partials/pipelines", response_class=HTMLResponse)
async def pipelines_partial(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default="all"),
    branch: str = Query(default=""),
) -> HTMLResponse:
    """Render auto-refreshing table rows plus OOB header counters."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db

    items, summary = await asyncio.gather(
        db.get_dashboard_items(search=q, status=status, branch=branch),
        db.get_dashboard_summary(),
    )

    return templates.TemplateResponse(
        request=request,
        name="partials/pipeline_rows.html",
        context={
            "items": items,
            "summary": summary,
            "read_only": settings.read_only_mode,
            "include_oob": True,
            "filter_q": q,
            "filter_status": status,
            "filter_branch": branch,
        },
    )


async def _load_trigger_yaml_context(
    client: BitbucketClient,
    repo_slug: str,
    branch: str,
) -> tuple[ParsedPipelinesYaml, str | None]:
    """Fetch and parse bitbucket-pipelines.yml for a repository branch."""
    yaml_error: str | None = None
    try:
        raw_yaml = await client.get_pipelines_yaml(repo_slug, ref=branch)
    except BitbucketAPIError as exc:
        return ParsedPipelinesYaml(), exc.message

    if raw_yaml is None:
        return ParsedPipelinesYaml(), f"No bitbucket-pipelines.yml found on branch '{branch}'."

    parsed = parse_bitbucket_pipelines_yaml(raw_yaml)
    if parsed.parse_error:
        yaml_error = parsed.parse_error
    return parsed, yaml_error


@router.get(
    "/partials/repos/{repo_slug}/trigger-modal",
    response_class=HTMLResponse,
    dependencies=[Depends(require_writable)],
)
async def trigger_modal(
    repo_slug: str,
    request: Request,
    branch: str | None = Query(default=None),
    custom_pipeline: str | None = Query(default=None),
) -> HTMLResponse:
    """Render the interactive Trigger Pipeline modal with branches and parsed YAML."""
    db: Database = request.app.state.db
    client: BitbucketClient = request.app.state.bitbucket_client

    repo = await db.get_repository(repo_slug)
    if repo is None:
        raise HTTPException(status_code=404, detail=f"Repository '{repo_slug}' not found.")

    branch_error: str | None = None
    try:
        branches = await client.list_branches(repo_slug)
    except BitbucketAPIError as exc:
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

    parsed_yaml, yaml_error = await _load_trigger_yaml_context(client, repo_slug, default_branch)
    custom_vars_map = {
        c.name: [v.model_dump() for v in c.variables]
        for c in parsed_yaml.custom
    }

    return templates.TemplateResponse(
        request=request,
        name="partials/trigger_modal.html",
        context={
            "repo": repo,
            "branches": branches,
            "selected_branch": default_branch,
            "selected_custom": custom_pipeline or "",
            "parsed_yaml": parsed_yaml,
            "custom_vars_json": json.dumps(custom_vars_map),
            "branch_error": branch_error,
            "yaml_error": yaml_error,
        },
    )


@router.get(
    "/partials/repos/{repo_slug}/trigger-vars",
    response_class=HTMLResponse,
    dependencies=[Depends(require_writable)],
)
async def trigger_vars_partial(
    repo_slug: str,
    request: Request,
    branch: str = Query(...),
    custom_pipeline: str = Query(default=""),
) -> HTMLResponse:
    """Re-parse bitbucket-pipelines.yml when the user changes branches inside the modal."""
    client: BitbucketClient = request.app.state.bitbucket_client
    parsed_yaml, yaml_error = await _load_trigger_yaml_context(client, repo_slug, branch)
    custom_vars_map = {
        c.name: [v.model_dump() for v in c.variables]
        for c in parsed_yaml.custom
    }

    return templates.TemplateResponse(
        request=request,
        name="partials/trigger_vars.html",
        context={
            "parsed_yaml": parsed_yaml,
            "selected_custom": custom_pipeline,
            "custom_vars_json": json.dumps(custom_vars_map),
            "yaml_error": yaml_error,
        },
    )


@router.get("/partials/repos/{repo_slug}/logs-modal", response_class=HTMLResponse)
async def logs_modal(
    repo_slug: str,
    request: Request,
    pipeline_uuid: str | None = Query(default=None),
) -> HTMLResponse:
    """Render the build details & step logs drawer for a repository."""
    db: Database = request.app.state.db
    client: BitbucketClient = request.app.state.bitbucket_client
    poller: PipelinePoller = request.app.state.poller

    repo = await db.get_repository(repo_slug)
    if repo is None:
        raise HTTPException(status_code=404, detail=f"Repository '{repo_slug}' not found.")

    runs = await db.get_recent_pipelines(repo_slug, limit=5)
    if not runs:
        await poller.refresh_repo(repo_slug)
        runs = await db.get_recent_pipelines(repo_slug, limit=5)

    selected_run = None
    if pipeline_uuid:
        selected_run = next((r for r in runs if r.uuid == pipeline_uuid), None)
    if selected_run is None and runs:
        selected_run = runs[0]

    steps: list[PipelineStep] = []
    steps_error: str | None = None
    if selected_run is not None:
        try:
            steps = await client.list_pipeline_steps(repo_slug, selected_run.uuid)
        except BitbucketAPIError as exc:
            steps_error = exc.message

    return templates.TemplateResponse(
        request=request,
        name="partials/logs_modal.html",
        context={
            "repo": repo,
            "runs": runs,
            "selected_run": selected_run,
            "steps": steps,
            "steps_error": steps_error,
        },
    )


@router.get(
    "/partials/repos/{repo_slug}/pipelines/{pipeline_uuid}/steps",
    response_class=HTMLResponse,
)
async def logs_steps_partial(
    repo_slug: str,
    pipeline_uuid: str,
    request: Request,
) -> HTMLResponse:
    """Render the step list panel when switching between recent builds in the logs drawer."""
    db: Database = request.app.state.db
    client: BitbucketClient = request.app.state.bitbucket_client

    selected_run = await db.get_pipeline(repo_slug, pipeline_uuid)
    steps: list[PipelineStep] = []
    steps_error: str | None = None
    try:
        steps = await client.list_pipeline_steps(repo_slug, pipeline_uuid)
    except BitbucketAPIError as exc:
        steps_error = exc.message

    return templates.TemplateResponse(
        request=request,
        name="partials/logs_steps.html",
        context={
            "repo_slug": repo_slug,
            "selected_run": selected_run,
            "pipeline_uuid": pipeline_uuid,
            "steps": steps,
            "steps_error": steps_error,
        },
    )


@router.get(
    "/partials/repos/{repo_slug}/pipelines/{pipeline_uuid}/steps/{step_uuid}/log",
    response_class=HTMLResponse,
)
async def step_log_partial(
    repo_slug: str,
    pipeline_uuid: str,
    step_uuid: str,
    request: Request,
    step_name: str = Query(default="Step Log"),
    active: bool = Query(default=False),
) -> HTMLResponse:
    """Render the raw monospace log viewer for a single pipeline step."""
    client: BitbucketClient = request.app.state.bitbucket_client
    log_error: str | None = None
    log_text = ""

    try:
        log_text = await client.get_step_log(repo_slug, pipeline_uuid, step_uuid)
    except BitbucketAPIError as exc:
        log_error = exc.message

    return templates.TemplateResponse(
        request=request,
        name="partials/step_log.html",
        context={
            "repo_slug": repo_slug,
            "pipeline_uuid": pipeline_uuid,
            "step_uuid": step_uuid,
            "step_name": step_name,
            "active": active,
            "log_text": log_text,
            "log_error": log_error,
        },
    )
