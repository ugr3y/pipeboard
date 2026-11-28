"""JSON, action, and webhook API routes for PipeBoard."""

from __future__ import annotations

import json
import logging
from html import escape
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse

from app.bitbucket_client import BitbucketAPIError, BitbucketClient
from app.config import Settings
from app.database import Database
from app.models import TriggerPipelineRequest, TriggerVariableInput
from app.poller import PipelinePoller
from app.security import (
    require_dashboard_auth,
    require_writable,
    verify_basic_credentials,
    verify_webhook_signature,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["api"])


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


async def _parse_trigger_request(request: Request) -> TriggerPipelineRequest:
    """Accept either JSON body or HTMX form-encoded trigger submissions."""
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        payload = await request.json()
        return TriggerPipelineRequest.model_validate(payload)

    form = await request.form()
    branch = str(form.get("branch") or "").strip()
    raw_custom = str(form.get("custom_pipeline") or "").strip()
    custom_pipeline = raw_custom or None

    keys = form.getlist("var_key")
    values = form.getlist("var_value")
    secured_indices = {str(v) for v in form.getlist("var_secured")}

    variables: list[TriggerVariableInput] = []
    for idx, raw_key in enumerate(keys):
        key = str(raw_key).strip()
        if not key:
            continue
        val = str(values[idx]) if idx < len(values) else ""
        # Support either index-based or key-based checkbox values.
        is_secured = str(idx) in secured_indices or key in secured_indices
        variables.append(TriggerVariableInput(key=key, value=val, secured=is_secured))

    if not branch:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Branch is required to trigger a pipeline.",
        )

    return TriggerPipelineRequest(
        branch=branch,
        custom_pipeline=custom_pipeline,
        variables=variables,
    )


@router.post("/sync", dependencies=[Depends(require_dashboard_auth)])
async def sync_now(request: Request) -> Response:
    """Trigger an immediate workspace repository and pipeline sync."""
    poller: PipelinePoller = request.app.state.poller
    try:
        result = await poller.sync_all()
    except BitbucketAPIError as exc:
        if _is_htmx(request):
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    "HX-Trigger": json.dumps(
                        {
                            "refresh-pipelines": True,
                            "show-toast": {
                                "message": f"Sync error: {exc.message}",
                                "type": "error",
                            },
                        }
                    )
                },
            )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.message) from exc

    if _is_htmx(request):
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "refresh-pipelines": True,
                        "show-toast": {
                            "message": f"Synced {result['refreshed']} pipeline repositories.",
                            "type": "success",
                        },
                    }
                )
            },
        )
    return JSONResponse(result)


@router.post(
    "/repos/{repo_slug}/trigger",
    dependencies=[Depends(require_dashboard_auth), Depends(require_writable)],
)
async def trigger_pipeline(
    repo_slug: str,
    request: Request,
    background_tasks: BackgroundTasks,
) -> Response:
    """Trigger a default/branch or custom pipeline on Bitbucket Cloud."""
    client: BitbucketClient = request.app.state.bitbucket_client
    db: Database = request.app.state.db
    poller: PipelinePoller = request.app.state.poller

    trigger_req = await _parse_trigger_request(request)

    try:
        run = await client.trigger_pipeline(
            repo_slug=repo_slug,
            branch=trigger_req.branch,
            custom_pipeline=trigger_req.custom_pipeline,
            variables=trigger_req.variables,
        )
    except BitbucketAPIError as exc:
        if _is_htmx(request):
            return Response(
                content=(
                    '<div class="rounded-lg border border-rose-500/40 bg-rose-500/10 '
                    'px-3 py-2 text-sm text-rose-200">'
                    f"{escape(exc.message)}</div>"
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
                media_type="text/html",
            )
        raise HTTPException(status_code=exc.status_code or 502, detail=exc.message) from exc

    repo = await db.get_repository(repo_slug)
    if repo is not None:
        await db.upsert_pipelines([run])
        await db.update_repo_poll_state(repo_slug, is_active_run=True)

    background_tasks.add_task(poller.refresh_repo, repo_slug)

    if _is_htmx(request):
        label = (
            f"custom:{trigger_req.custom_pipeline}"
            if trigger_req.custom_pipeline
            else trigger_req.branch
        )
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "refresh-pipelines": True,
                        "close-modal": True,
                        "show-toast": {
                            "message": f"Triggered #{run.build_number} on {repo_slug} ({label})",
                            "type": "success",
                        },
                    }
                )
            },
        )

    return JSONResponse(run.model_dump(), status_code=status.HTTP_201_CREATED)


@router.post(
    "/repos/{repo_slug}/rerun",
    dependencies=[Depends(require_dashboard_auth), Depends(require_writable)],
)
async def rerun_pipeline(
    repo_slug: str,
    request: Request,
    background_tasks: BackgroundTasks,
    pipeline_uuid: str | None = None,
) -> Response:
    """Re-run a previous pipeline execution (latest cached run if pipeline_uuid is omitted)."""
    db: Database = request.app.state.db
    client: BitbucketClient = request.app.state.bitbucket_client
    poller: PipelinePoller = request.app.state.poller

    target_run = None
    if pipeline_uuid:
        target_run = await db.get_pipeline(repo_slug, pipeline_uuid)
    else:
        recent = await db.get_recent_pipelines(repo_slug, limit=1)
        target_run = recent[0] if recent else None

    if target_run is None:
        repo = await db.get_repository(repo_slug)
        if repo is None:
            raise HTTPException(status_code=404, detail=f"Repository '{repo_slug}' not found.")
        branch = repo.mainbranch or "main"
        custom_pipeline = None
    else:
        branch = target_run.ref_name or "main"
        custom_pipeline = target_run.selector_pattern if target_run.is_custom else None

    try:
        run = await client.trigger_pipeline(
            repo_slug=repo_slug,
            branch=branch,
            custom_pipeline=custom_pipeline,
        )
    except BitbucketAPIError as exc:
        if _is_htmx(request):
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    "HX-Trigger": json.dumps(
                        {
                            "show-toast": {
                                "message": f"Re-run failed: {exc.message}",
                                "type": "error",
                            }
                        }
                    )
                },
            )
        raise HTTPException(status_code=exc.status_code or 502, detail=exc.message) from exc

    await db.upsert_pipelines([run])
    await db.update_repo_poll_state(repo_slug, is_active_run=True)
    background_tasks.add_task(poller.refresh_repo, repo_slug)

    if _is_htmx(request):
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "refresh-pipelines": True,
                        "show-toast": {
                            "message": (
                                f"Re-ran {repo_slug} ({branch}) as build #{run.build_number}"
                            ),
                            "type": "success",
                        },
                    }
                )
            },
        )
    return JSONResponse(run.model_dump(), status_code=status.HTTP_201_CREATED)


@router.get(
    "/repos/{repo_slug}/pipelines/{pipeline_uuid}/steps",
    dependencies=[Depends(require_dashboard_auth)],
)
async def list_steps(repo_slug: str, pipeline_uuid: str, request: Request) -> list[dict[str, Any]]:
    """Return JSON steps for a pipeline execution."""
    client: BitbucketClient = request.app.state.bitbucket_client
    try:
        steps = await client.list_pipeline_steps(repo_slug, pipeline_uuid)
    except BitbucketAPIError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=exc.message) from exc
    return [step.model_dump() for step in steps]


@router.get(
    "/repos/{repo_slug}/pipelines/{pipeline_uuid}/steps/{step_uuid}/log",
    dependencies=[Depends(require_dashboard_auth)],
)
async def get_step_log(
    repo_slug: str,
    pipeline_uuid: str,
    step_uuid: str,
    request: Request,
) -> PlainTextResponse:
    """Return plain-text terminal log output for a pipeline step."""
    client: BitbucketClient = request.app.state.bitbucket_client
    try:
        log_text = await client.get_step_log(repo_slug, pipeline_uuid, step_uuid)
    except BitbucketAPIError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=exc.message) from exc
    return PlainTextResponse(log_text)


@router.post("/webhooks/bitbucket", status_code=status.HTTP_202_ACCEPTED)
async def bitbucket_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Receive Bitbucket Cloud push/pipeline webhook events and refresh the affected repo."""
    settings: Settings = request.app.state.settings
    poller: PipelinePoller = request.app.state.poller

    raw_body = await request.body()

    if settings.webhook_secret:
        sig = request.headers.get("X-Hub-Signature-256") or request.headers.get("X-Hub-Signature")
        if not verify_webhook_signature(raw_body, sig, settings.webhook_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing webhook signature.",
            )
    elif settings.auth_enabled and not verify_basic_credentials(
        request.headers.get("Authorization"),
        settings,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required (configure WEBHOOK_SECRET or send Basic Auth).",
            headers={"WWW-Authenticate": 'Basic realm="PipeBoard"'},
        )

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.") from exc

    repo_obj = payload.get("repository") or {}
    repo_slug = repo_obj.get("slug")
    if not repo_slug and repo_obj.get("full_name"):
        repo_slug = str(repo_obj["full_name"]).split("/")[-1]
    if not repo_slug and repo_obj.get("name"):
        repo_slug = str(repo_obj["name"]).strip().lower().replace(" ", "-")

    if not repo_slug:
        return {"status": "ignored", "reason": "No repository slug found in payload."}

    if not settings.compiled_repo_filter.search(str(repo_slug)):
        return {"status": "ignored", "repo": repo_slug, "reason": "Excluded by REPO_FILTER_REGEX."}

    event_key = request.headers.get("X-Event-Key", "unknown")
    logger.info("Received Bitbucket webhook (%s) for repository %s", event_key, repo_slug)
    background_tasks.add_task(poller.refresh_repo, str(repo_slug), force_probe=True)

    return {"status": "accepted", "event": event_key, "repo": repo_slug}
