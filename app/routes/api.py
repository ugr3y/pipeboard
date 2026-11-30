"""JSON, action, and webhook API routes for PipeBoard."""

from __future__ import annotations

import json
import logging
import math
from html import escape
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ValidationError

from app.config import Settings
from app.database import Database
from app.models import ProviderType, TriggerPipelineRequest, TriggerVariableInput, make_repo_key
from app.poller import PipelinePoller, SyncInterruptedError
from app.providers.base import ProviderAPIError, ProviderRateLimitError
from app.routes._helpers import resolve_repo_and_provider
from app.security import (
    SHA256_ONLY,
    require_configured,
    require_dashboard_auth,
    require_same_origin,
    require_writable,
    verify_basic_credentials,
    verify_webhook_signature,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["api"])

_GITHUB_REFRESH_EVENTS = frozenset({"workflow_run", "workflow_job", "push"})
# The replacement poller begins its own sync immediately; API clients may retry soon.
_SYNC_INTERRUPTED_RETRY_AFTER = "5"


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


async def _parse_trigger_request(request: Request) -> TriggerPipelineRequest:
    """Accept either JSON body or HTMX form-encoded trigger submissions."""
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            payload = await request.json()
        except RecursionError as exc:
            # json.loads raises RecursionError (not JSONDecodeError) on very deep nesting.
            raise HTTPException(
                status_code=422,
                detail="Invalid JSON body: nesting too deep.",
            ) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid JSON body: {exc}",
            ) from exc
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=422,
                detail="JSON trigger body must be an object.",
            )
        try:
            parsed = TriggerPipelineRequest.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=json.loads(exc.json(include_url=False, include_input=False)),
            ) from exc
        parsed.branch = parsed.branch.strip()
        if not parsed.branch:
            raise HTTPException(
                status_code=422,
                detail="Branch is required to trigger a pipeline.",
            )
        if parsed.custom_pipeline is not None:
            parsed.custom_pipeline = parsed.custom_pipeline.strip() or None
        # Match the form path: trim variable keys and drop rows whose key is blank.
        parsed.variables = [
            var.model_copy(update={"key": var.key.strip()})
            for var in parsed.variables
            if var.key.strip()
        ]
        return parsed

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
            status_code=422,
            detail="Branch is required to trigger a pipeline.",
        )

    return TriggerPipelineRequest(
        branch=branch,
        custom_pipeline=custom_pipeline,
        variables=variables,
    )


@router.post(
    "/sync",
    dependencies=[
        Depends(require_dashboard_auth),
        Depends(require_configured),
        Depends(require_same_origin),
    ],
)
async def sync_now(request: Request) -> Response:
    """Trigger an immediate repository and pipeline sync across all configured providers."""
    poller: PipelinePoller = request.app.state.poller
    try:
        result = await poller.sync_all()
    except SyncInterruptedError as exc:
        # A settings reload replaced the poller mid-sync (PB-044). Not an error for the
        # user: the new poller starts its own full sync straight away.
        if _is_htmx(request):
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    "HX-Trigger": json.dumps(
                        {
                            "refresh-pipelines": True,
                            "show-toast": {
                                "message": (
                                    "Settings changed during the sync; a fresh sync has "
                                    "started automatically."
                                ),
                                "type": "info",
                            },
                        }
                    )
                },
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers={"Retry-After": _SYNC_INTERRUPTED_RETRY_AFTER},
        ) from exc
    except ProviderRateLimitError as exc:
        if _is_htmx(request):
            toast_msg = (
                exc.message
                if exc.message.lower().startswith("sync ")
                else f"Sync error: {exc.message}"
            )
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    "HX-Trigger": json.dumps(
                        {
                            "refresh-pipelines": True,
                            "show-toast": {
                                "message": toast_msg,
                                "type": "error",
                            },
                        }
                    )
                },
            )
        headers: dict[str, str] = {}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(max(1, math.ceil(exc.retry_after)))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=exc.message,
            headers=headers or None,
        ) from exc
    except ProviderAPIError as exc:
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
        db: Database = request.app.state.db
        sync_warning = await db.get_state("last_sync_error")
        skipped_providers: list[str] = result.get("skipped_providers") or []
        incomplete_providers: list[str] = result.get("incomplete_providers") or []
        notes: list[str] = []
        if skipped_providers:
            notes.append(f"skipped rate-limited: {', '.join(skipped_providers)}")
        if incomplete_providers:
            notes.append(f"incomplete discovery: {', '.join(incomplete_providers)}")
        if sync_warning and not incomplete_providers:
            notes.append("with warnings")
        if notes:
            toast_message = (
                f"Synced {result['refreshed']} pipeline repositories ({'; '.join(notes)})."
            )
            toast_type = "error"
        else:
            toast_message = f"Synced {result['refreshed']} pipeline repositories."
            toast_type = "success"
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "refresh-pipelines": True,
                        "show-toast": {
                            "message": toast_message,
                            "type": toast_type,
                        },
                    }
                )
            },
        )
    return JSONResponse(result)


@router.post(
    "/repos/{repo_key:path}/trigger",
    dependencies=[
        Depends(require_dashboard_auth),
        Depends(require_configured),
        Depends(require_same_origin),
        Depends(require_writable),
    ],
)
async def trigger_pipeline(
    repo_key: str,
    request: Request,
    background_tasks: BackgroundTasks,
) -> Response:
    """Trigger a pipeline (Bitbucket) or workflow_dispatch workflow (GitHub)."""
    db: Database = request.app.state.db
    poller: PipelinePoller = request.app.state.poller

    repo, provider, exists_in_db = await resolve_repo_and_provider(request, repo_key)
    trigger_req = await _parse_trigger_request(request)

    try:
        run = await provider.trigger_pipeline(repo, trigger_req)
    except ProviderAPIError as exc:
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

    if run is not None:
        if exists_in_db:
            await db.upsert_pipelines([run])
            await db.update_repo_poll_state(repo.repo_key, is_active_run=True)

        background_tasks.add_task(poller.refresh_repo, repo.repo_key)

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
                                "message": (
                                    f"Triggered #{run.build_number} on {repo.slug} ({label})"
                                ),
                                "type": "success",
                            },
                        }
                    )
                },
            )

        return JSONResponse(run.model_dump(), status_code=status.HTTP_201_CREATED)

    # Asynchronous dispatch (e.g., GitHub Actions 204 No Content).
    if exists_in_db:
        await db.update_repo_poll_state(repo.repo_key, is_active_run=True)

    background_tasks.add_task(
        poller.refresh_repo,
        repo.repo_key,
        delay_seconds=poller.async_refresh_delay,
    )

    if _is_htmx(request):
        display_repo = repo.full_name or repo.slug
        workflow_id = (trigger_req.custom_pipeline or "").strip()
        resolved_name: str | None = None
        if workflow_id:
            cached_fn = getattr(provider, "get_cached_workflow_name", None)
            if callable(cached_fn):
                resolved_name = cached_fn(
                    repo.repo_key, workflow_id, branch=trigger_req.branch.strip()
                )
            if not resolved_name:
                # The dispatch already succeeded: a failing name lookup (e.g. SQLite busy or
                # closing) must only degrade the toast label, never turn this into a 500 that
                # leaves the modal open and invites a duplicate dispatch.
                try:
                    resolved_name = await db.get_workflow_name(repo.repo_key, workflow_id)
                except Exception as exc:
                    logger.warning(
                        "Workflow name lookup for %s/%s failed after dispatch: %s",
                        repo.repo_key,
                        workflow_id,
                        exc,
                    )
                    resolved_name = None
        workflow_label = resolved_name or workflow_id
        branch_label = trigger_req.branch.strip()
        if workflow_label and branch_label:
            label = f"{workflow_label} · {branch_label}"
        else:
            label = workflow_label or branch_label
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "refresh-pipelines": True,
                        "close-modal": True,
                        "show-toast": {
                            "message": (
                                f"Workflow dispatch queued on {display_repo} ({label}); "
                                "refreshing shortly."
                            ),
                            "type": "success",
                        },
                    }
                )
            },
        )

    return JSONResponse(
        {
            "status": "queued",
            "provider": repo.provider.value,
            "repo_key": repo.repo_key,
            "branch": trigger_req.branch,
            "workflow": trigger_req.custom_pipeline,
            "message": "Workflow dispatch queued; run details will appear shortly.",
        },
        status_code=status.HTTP_202_ACCEPTED,
    )


@router.post(
    "/repos/{repo_key:path}/rerun",
    dependencies=[
        Depends(require_dashboard_auth),
        Depends(require_configured),
        Depends(require_same_origin),
        Depends(require_writable),
    ],
)
async def rerun_pipeline(
    repo_key: str,
    request: Request,
    background_tasks: BackgroundTasks,
    pipeline_uuid: str | None = None,
) -> Response:
    """Re-run a previous pipeline execution (latest cached run if pipeline_uuid is omitted)."""
    db: Database = request.app.state.db
    poller: PipelinePoller = request.app.state.poller

    repo, provider, exists_in_db = await resolve_repo_and_provider(request, repo_key)

    target_run = None
    if pipeline_uuid:
        target_run = await db.get_pipeline(repo.repo_key, pipeline_uuid)
        if target_run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Pipeline run '{pipeline_uuid}' not found "
                    f"for repository '{repo.repo_key}'."
                ),
            )
    else:
        recent = await db.get_recent_pipelines(repo.repo_key, limit=1)
        target_run = recent[0] if recent else None

    if target_run is None and not exists_in_db:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository '{repo_key}' not found.",
        )

    try:
        run = await provider.rerun_pipeline(repo, target_run)
    except ProviderAPIError as exc:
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

    if run is not None:
        if exists_in_db:
            await db.upsert_pipelines([run])
            await db.update_repo_poll_state(repo.repo_key, is_active_run=True)
        background_tasks.add_task(poller.refresh_repo, repo.repo_key)

        if _is_htmx(request):
            branch = run.ref_name or repo.mainbranch or "main"
            return Response(
                status_code=status.HTTP_204_NO_CONTENT,
                headers={
                    "HX-Trigger": json.dumps(
                        {
                            "refresh-pipelines": True,
                            "show-toast": {
                                "message": (
                                    f"Re-ran {repo.slug} ({branch}) as build #{run.build_number}"
                                ),
                                "type": "success",
                            },
                        }
                    )
                },
            )
        return JSONResponse(run.model_dump(), status_code=status.HTTP_201_CREATED)

    # Asynchronous native re-run (e.g., GitHub Actions).
    if exists_in_db:
        await db.update_repo_poll_state(repo.repo_key, is_active_run=True)
    background_tasks.add_task(
        poller.refresh_repo,
        repo.repo_key,
        delay_seconds=poller.async_refresh_delay,
    )

    if _is_htmx(request):
        display_repo = repo.full_name or repo.slug
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "refresh-pipelines": True,
                        "show-toast": {
                            "message": (
                                f"Workflow re-run queued for {display_repo}; refreshing shortly."
                            ),
                            "type": "success",
                        },
                    }
                )
            },
        )

    return JSONResponse(
        {
            "status": "queued",
            "provider": repo.provider.value,
            "repo_key": repo.repo_key,
            "run_uuid": target_run.uuid if target_run else None,
            "message": "Workflow re-run queued; status will update shortly.",
        },
        status_code=status.HTTP_202_ACCEPTED,
    )


@router.get(
    "/repos/{repo_key:path}/pipelines/{pipeline_uuid}/steps/{step_uuid}/log",
    dependencies=[Depends(require_dashboard_auth), Depends(require_configured)],
)
async def get_step_log(
    repo_key: str,
    pipeline_uuid: str,
    step_uuid: str,
    request: Request,
) -> PlainTextResponse:
    """Return plain-text terminal log output for a pipeline step or GitHub job."""
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)
    try:
        log_text = await provider.get_step_log(repo, pipeline_uuid, step_uuid)
    except ProviderAPIError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=exc.message) from exc
    return PlainTextResponse(log_text)


@router.get(
    "/repos/{repo_key:path}/pipelines/{pipeline_uuid}/steps",
    dependencies=[Depends(require_dashboard_auth), Depends(require_configured)],
)
async def list_steps(
    repo_key: str,
    pipeline_uuid: str,
    request: Request,
) -> list[dict[str, Any]]:
    """Return JSON steps (or GitHub jobs) for a pipeline execution."""
    repo, provider, _ = await resolve_repo_and_provider(request, repo_key)
    try:
        steps = await provider.list_steps(repo, pipeline_uuid)
    except ProviderAPIError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=exc.message) from exc
    return [step.model_dump() for step in steps]


MAX_WEBHOOK_BODY_BYTES = 25 * 1024 * 1024  # GitHub caps webhook payloads at 25 MB.
_GITHUB_WORKFLOWS_DIR = ".github/workflows/"
# GitHub lists at most 20 commits in a push payload; a full list may be truncated.
_GITHUB_PUSH_COMMIT_LIMIT = 20
_BITBUCKET_PIPELINE_EVENTS = frozenset({"repo:commit_status_created", "repo:commit_status_updated"})


def _payload_str(obj: dict[str, Any], key: str) -> str:
    """Return a stripped string field from a webhook payload, ignoring non-string values."""
    value = obj.get(key)
    return value.strip() if isinstance(value, str) else ""


def _require_webhook_auth(request: Request, settings: Settings, secret: str) -> None:
    """Reject deliveries before reading the body when webhooks cannot be authenticated.

    A webhook secret is verified later against the body. Without one, the Basic Auth
    fallback (``DASHBOARD_PASSWORD``) is checked here; with neither, webhooks are disabled.
    """
    if secret:
        return
    if not settings.auth_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Webhooks are disabled: configure a webhook secret "
                "(WEBHOOK_SECRET / GITHUB_WEBHOOK_SECRET) or DASHBOARD_PASSWORD."
            ),
        )
    if not verify_basic_credentials(request.headers.get("Authorization"), settings):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required (configure a webhook secret or send Basic Auth).",
            headers={"WWW-Authenticate": 'Basic realm="PipeBoard"'},
        )


async def _read_bounded_body(request: Request, max_bytes: int = MAX_WEBHOOK_BODY_BYTES) -> bytes:
    """Read the request body, failing with 413 as soon as it exceeds ``max_bytes``."""
    too_large = HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=f"Webhook payload exceeds {max_bytes // (1024 * 1024)} MB.",
    )
    content_length = request.headers.get("Content-Length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.") from exc
        if declared < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.")
        if declared > max_bytes:
            raise too_large

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise too_large
        body.extend(chunk)
    return bytes(body)


def _signature_header_usable(header: str | None, allowed_algorithms: frozenset[str]) -> bool:
    """Return whether a signature header could verify, without needing the body."""
    if not header or "=" not in header:
        return False
    return header.split("=", 1)[0].strip().lower() in allowed_algorithms


def _reject_bad_signature(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def _parse_json_object(raw_body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object.")
    return payload


def _github_push_touches_workflows(payload: dict[str, Any]) -> bool:
    """Return whether a GitHub push may have changed ``.github/workflows/``.

    Errs towards ``True`` when the commit list is missing, malformed or possibly truncated.
    """
    commits = payload.get("commits")
    if not isinstance(commits, list) or len(commits) >= _GITHUB_PUSH_COMMIT_LIMIT:
        return True
    for commit in commits:
        if not isinstance(commit, dict):
            return True
        for field in ("added", "modified", "removed"):
            paths = commit.get(field) or []
            if not isinstance(paths, list):
                return True
            if any(isinstance(p, str) and p.startswith(_GITHUB_WORKFLOWS_DIR) for p in paths):
                return True
    return False


# Setup Mode answers 503 (so the sender retries later) before any webhook auth or body read.
@router.post(
    "/webhooks/bitbucket",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_configured)],
)
async def bitbucket_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Receive Bitbucket Cloud push/pipeline webhook events and refresh the affected repo."""
    settings: Settings = request.app.state.settings
    poller: PipelinePoller = request.app.state.poller

    _require_webhook_auth(request, settings, settings.webhook_secret)

    sig_header: str | None = None
    allowed = SHA256_ONLY
    if settings.webhook_secret:
        sig_header = request.headers.get("X-Hub-Signature-256")
        if sig_header is None:
            # Legacy header: Bitbucket may still send sha1 here.
            sig_header = request.headers.get("X-Hub-Signature")
            allowed = frozenset({"sha256", "sha1"})
        # Reject missing/unsupported signatures before buffering up to 25 MB.
        if not _signature_header_usable(sig_header, allowed):
            raise _reject_bad_signature("Invalid or missing webhook signature.")

    raw_body = await _read_bounded_body(request)

    if settings.webhook_secret and not verify_webhook_signature(
        raw_body, sig_header, settings.webhook_secret, allowed_algorithms=allowed
    ):
        raise _reject_bad_signature("Invalid or missing webhook signature.")

    if not settings.bitbucket_enabled:
        return {"status": "ignored", "reason": "Bitbucket provider is not enabled."}

    payload = _parse_json_object(raw_body)
    repo_obj = payload.get("repository")
    if not isinstance(repo_obj, dict):
        repo_obj = {}

    full_name = _payload_str(repo_obj, "full_name")
    repo_slug = _payload_str(repo_obj, "slug")
    if not repo_slug and full_name:
        repo_slug = full_name.split("/")[-1]
    if not repo_slug:
        name = _payload_str(repo_obj, "name")
        repo_slug = name.lower().replace(" ", "-")

    if not repo_slug:
        return {"status": "ignored", "reason": "No repository slug found in payload."}

    workspace_obj = repo_obj.get("workspace")
    workspace = _payload_str(workspace_obj, "slug") if isinstance(workspace_obj, dict) else ""
    if not workspace and "/" in full_name:
        workspace = full_name.split("/", 1)[0].strip()
    if workspace and workspace.lower() != settings.bitbucket_workspace.lower():
        return {
            "status": "ignored",
            "repo": repo_slug,
            "reason": "Excluded by BITBUCKET_WORKSPACE.",
        }

    if not settings.compiled_repo_filter.search(repo_slug):
        return {"status": "ignored", "repo": repo_slug, "reason": "Excluded by REPO_FILTER_REGEX."}

    event_key = request.headers.get("X-Event-Key", "unknown")
    repo_key = make_repo_key(ProviderType.BITBUCKET, repo_slug)
    logger.info("Received Bitbucket webhook (%s) for repository %s", event_key, repo_slug)
    # Push payloads carry no file list, so any push may have changed bitbucket-pipelines.yml.
    background_tasks.add_task(
        poller.handle_webhook,
        repo_key,
        force_probe=event_key == "repo:push",
        pipeline_activity=event_key in _BITBUCKET_PIPELINE_EVENTS,
    )

    return {"status": "accepted", "event": event_key, "repo": repo_slug}


@router.post("/webhooks/github", dependencies=[Depends(require_configured)])
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    """Receive GitHub Actions/push webhook events and refresh the affected repository."""
    settings: Settings = request.app.state.settings
    poller: PipelinePoller = request.app.state.poller

    secret = settings.effective_github_webhook_secret
    _require_webhook_auth(request, settings, secret)
    sig_header = request.headers.get("X-Hub-Signature-256")
    # Reject missing/unsupported signatures before buffering up to 25 MB.
    if secret and not _signature_header_usable(sig_header, SHA256_ONLY):
        raise _reject_bad_signature("Invalid or missing GitHub webhook signature.")

    raw_body = await _read_bounded_body(request)

    if secret and not verify_webhook_signature(raw_body, sig_header, secret):
        raise _reject_bad_signature("Invalid or missing GitHub webhook signature.")

    payload = _parse_json_object(raw_body)

    event_name = request.headers.get("X-GitHub-Event", "").strip().lower()
    if event_name == "ping":
        return JSONResponse(
            {"status": "ok", "event": "ping", "zen": payload.get("zen")},
            status_code=status.HTTP_200_OK,
        )

    if not settings.github_enabled:
        return JSONResponse(
            {
                "status": "ignored",
                "event": event_name or "unknown",
                "reason": "GitHub provider is not enabled.",
            },
            status_code=status.HTTP_202_ACCEPTED,
        )

    if event_name not in _GITHUB_REFRESH_EVENTS:
        return JSONResponse(
            {
                "status": "ignored",
                "event": event_name or "unknown",
                "reason": "Unsupported GitHub event.",
            },
            status_code=status.HTTP_202_ACCEPTED,
        )

    repo_obj = payload.get("repository")
    if not isinstance(repo_obj, dict):
        repo_obj = {}

    full_name = _payload_str(repo_obj, "full_name")
    repo_name = _payload_str(repo_obj, "name")
    if not full_name:
        owner_obj = repo_obj.get("owner")
        owner_login = _payload_str(owner_obj, "login") if isinstance(owner_obj, dict) else ""
        if owner_login and repo_name:
            full_name = f"{owner_login}/{repo_name}"

    if not full_name or "/" not in full_name:
        return JSONResponse(
            {
                "status": "ignored",
                "event": event_name,
                "reason": "No repository full_name found in payload.",
            },
            status_code=status.HTTP_202_ACCEPTED,
        )

    owner_name, derived_slug = full_name.split("/", 1)
    if not repo_name:
        repo_name = derived_slug

    if settings.github_owner and owner_name.lower() != settings.github_owner.lower():
        return JSONResponse(
            {
                "status": "ignored",
                "event": event_name,
                "repo": full_name,
                "reason": "Excluded by GITHUB_OWNER.",
            },
            status_code=status.HTTP_202_ACCEPTED,
        )

    if not (
        settings.compiled_repo_filter.search(repo_name)
        or settings.compiled_repo_filter.search(full_name)
    ):
        return JSONResponse(
            {
                "status": "ignored",
                "event": event_name,
                "repo": full_name,
                "reason": "Excluded by REPO_FILTER_REGEX.",
            },
            status_code=status.HTTP_202_ACCEPTED,
        )

    repo_key = make_repo_key(ProviderType.GITHUB, repo_name, full_name)
    logger.info("Received GitHub webhook (%s) for repository %s", event_name, full_name)
    is_push = event_name == "push"
    background_tasks.add_task(
        poller.handle_webhook,
        repo_key,
        force_probe=is_push and _github_push_touches_workflows(payload),
        pipeline_activity=not is_push,
    )

    return JSONResponse(
        {
            "status": "accepted",
            "event": event_name,
            "repo": full_name,
            "repo_key": repo_key,
        },
        status_code=status.HTTP_202_ACCEPTED,
    )
