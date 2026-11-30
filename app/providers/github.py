"""Async GitHub Actions REST API client and CIProvider implementation."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlparse

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.models import (
    CustomPipelineDef,
    ParsedPipelinesYaml,
    PipelineRun,
    PipelineStatus,
    PipelineStep,
    ProviderCapabilities,
    ProviderType,
    Repository,
    TriggerPipelineRequest,
    make_repo_key,
)
from app.providers.base import (
    USER_AGENT,
    ProviderAPIError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    StreamingLogTailBuffer,
    strip_ansi,
    truncate_log_tail,
    validate_same_api_url,
)
from app.workflow_parser import parse_github_workflow_yaml

logger = logging.getLogger(__name__)

_LINK_ENTRY_RE = re.compile(r"<([^>]+)>([^<]*)")
_REL_NEXT_RE = re.compile(r';\s*rel\s*=\s*"?next"?(?:\s*;|\s*,|\s*$)', re.IGNORECASE)
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_SECONDARY_RATE_LIMIT_MARKERS = ("secondary rate limit", "abuse detection")
_AMBIGUOUS_REF_EVENTS = frozenset({"push", "create", "delete", "workflow_dispatch"})
_MAX_LOG_REDIRECTS = 3
_LOG_STREAM_CHUNK_SIZE = 65_536

MIN_RATE_LIMIT_FALLBACK_SECONDS = 60.0
MAX_RATE_LIMIT_WINDOW_SECONDS = 86_400.0
MAX_INLINE_RETRY_SLEEP_SECONDS = 5.0

OwnerType = Literal["auto", "org", "user"]


class GitHubAPIError(ProviderAPIError):
    """Base error raised when the GitHub REST API returns an unexpected response."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after,
            provider=ProviderType.GITHUB,
        )


class GitHubRateLimitError(GitHubAPIError, ProviderRateLimitError):
    """Raised when GitHub enforces primary or secondary API rate limits."""


class GitHubNotFoundError(GitHubAPIError, ProviderNotFoundError):
    """Raised when a requested GitHub resource returns HTTP 404."""


def parse_link_next(link_header: str | None) -> str | None:
    """Extract the `rel=\"next\"` URL from an RFC 5988 GitHub `Link` header."""
    if not link_header:
        return None
    for match in _LINK_ENTRY_RE.finditer(link_header):
        url, params = match.group(1), match.group(2)
        if _REL_NEXT_RE.search(params):
            return url.strip()
    return None


def normalize_github_status(
    status: str | None,
    conclusion: str | None = None,
) -> tuple[PipelineStatus, str, str | None]:
    """Normalize GitHub Actions run/job `status` + `conclusion` into `PipelineStatus`.

    Note: GitHub's `neutral` conclusion represents a non-failing completion and is mapped
    to `PipelineStatus.SUCCESSFUL` (while retaining `raw_result="NEUTRAL"`) so dashboards
    do not raise false failure alerts.
    """
    norm_status = (status or "").strip().lower()
    norm_conclusion = (conclusion or "").strip().lower() or None
    raw_state = norm_status.upper()
    raw_result = norm_conclusion.upper() if norm_conclusion else None

    if norm_status in {"queued", "requested", "pending"}:
        return PipelineStatus.PENDING, raw_state, raw_result

    if norm_status == "waiting":
        return PipelineStatus.PAUSED, raw_state, raw_result

    if norm_status == "in_progress":
        return PipelineStatus.IN_PROGRESS, raw_state, raw_result

    if norm_status == "completed":
        conclusion_map = {
            "success": PipelineStatus.SUCCESSFUL,
            "neutral": PipelineStatus.SUCCESSFUL,
            "failure": PipelineStatus.FAILED,
            "startup_failure": PipelineStatus.FAILED,
            "timed_out": PipelineStatus.EXPIRED,
            "cancelled": PipelineStatus.STOPPED,
            "skipped": PipelineStatus.STOPPED,
            "stale": PipelineStatus.STOPPED,
            "action_required": PipelineStatus.PAUSED,
        }
        mapped = conclusion_map.get(norm_conclusion or "", PipelineStatus.UNKNOWN)
        return mapped, raw_state, raw_result

    return PipelineStatus.UNKNOWN, raw_state, raw_result


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _compute_duration_seconds(start_iso: Any, end_iso: Any) -> int | None:
    start = _parse_iso_datetime(start_iso)
    end = _parse_iso_datetime(end_iso)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds()))


def _extract_github_run_id(pipeline_uuid: str) -> str:
    cleaned = pipeline_uuid.strip()
    if cleaned.startswith("gh:"):
        cleaned = cleaned[3:]
    if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
        raise GitHubAPIError("Invalid GitHub workflow run identifier.", status_code=400)
    return cleaned


def _extract_github_job_id(step_uuid: str) -> str:
    cleaned = step_uuid.strip()
    if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
        raise GitHubAPIError("Invalid GitHub job identifier.", status_code=400)
    return cleaned


def _validate_github_workflow_id(workflow_id: str) -> str:
    cleaned = workflow_id.strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned:
        raise GitHubAPIError("Invalid GitHub workflow identifier.", status_code=400)
    return cleaned


def parse_workflow_run_payload(repo: Repository, payload: dict[str, Any]) -> PipelineRun:
    """Convert a GitHub Actions workflow run JSON object into a `PipelineRun`."""
    raw_id = payload.get("id")
    if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id <= 0:
        raise GitHubAPIError(f"Invalid GitHub workflow run id: {raw_id!r}", status_code=502)

    raw_status = payload.get("status")
    raw_conclusion = payload.get("conclusion")
    if raw_status is not None and not isinstance(raw_status, str):
        raise GitHubAPIError(
            f"Invalid GitHub workflow run status: {raw_status!r}", status_code=502
        )
    if raw_conclusion is not None and not isinstance(raw_conclusion, str):
        raise GitHubAPIError(
            f"Invalid GitHub workflow run conclusion: {raw_conclusion!r}", status_code=502
        )
    status, raw_state, raw_result = normalize_github_status(raw_status, raw_conclusion)

    is_completed = str(raw_status or "").strip().lower() == "completed"
    created_at = payload.get("created_at")
    started_at = payload.get("run_started_at") or created_at
    updated_at = payload.get("updated_at")
    completed_on = updated_at if is_completed else None
    duration_seconds = (
        _compute_duration_seconds(started_at, updated_at) if is_completed else None
    )

    head_commit = payload.get("head_commit") or {}
    actor = payload.get("actor") or payload.get("triggering_actor") or {}
    head_branch = payload.get("head_branch")
    event = payload.get("event")
    if event is not None and not isinstance(event, str):
        raise GitHubAPIError(f"Invalid GitHub workflow run event: {event!r}", status_code=502)
    event_norm = (event or "").strip().lower()
    if not head_branch:
        ref_type: str | None = None
    elif event_norm == "release":
        ref_type = "tag"
    elif event_norm in _AMBIGUOUS_REF_EVENTS:
        ref_type = "ref"
    else:
        ref_type = "branch"
    workflow_id_raw = payload.get("workflow_id")

    raw_run_number = payload.get("run_number")
    if raw_run_number is None:
        build_number = 0
    elif isinstance(raw_run_number, bool):
        raise GitHubAPIError(
            f"Invalid GitHub workflow run_number: {raw_run_number!r}", status_code=502
        )
    else:
        try:
            build_number = int(raw_run_number)
        except (TypeError, ValueError) as exc:
            raise GitHubAPIError(
                f"Invalid GitHub workflow run_number: {raw_run_number!r}", status_code=502
            ) from exc

    try:
        return PipelineRun(
            uuid=f"gh:{raw_id}",
            provider=ProviderType.GITHUB,
            repo_key=repo.repo_key,
            repo_slug=repo.slug,
            build_number=build_number,
            status=status,
            raw_state=raw_state,
            raw_result=raw_result,
            ref_type=ref_type,
            ref_name=head_branch,
            selector_type=event,
            selector_pattern=payload.get("name"),
            workflow_id=str(workflow_id_raw) if workflow_id_raw is not None else None,
            workflow_name=payload.get("name"),
            run_url=payload.get("html_url"),
            commit_hash=payload.get("head_sha"),
            commit_message=head_commit.get("message") if isinstance(head_commit, dict) else None,
            creator_name=actor.get("login") if isinstance(actor, dict) else None,
            created_on=created_at,
            completed_on=completed_on,
            duration_seconds=duration_seconds,
        )
    except ValidationError as exc:
        raise GitHubAPIError(
            f"Malformed GitHub workflow run payload: {exc}", status_code=502
        ) from exc


class GitHubProvider:
    """Async GitHub Actions CIProvider implementation."""

    provider_type: ProviderType = ProviderType.GITHUB
    display_name: str = "GitHub Actions"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_live_logs=False,
        supports_secured_vars=False,
        supports_adhoc_vars=False,
        supports_native_rerun=True,
        supports_default_pipeline=False,
    )

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        token: str | None = None,
        owner: str | None = None,
        owner_type: OwnerType | None = None,
        api_base: str | None = None,
        repo_filter_regex: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        blob_transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 3,
        base_backoff: float = 1.0,
        max_inline_retry_sleep: float = MAX_INLINE_RETRY_SLEEP_SECONDS,
        on_rate_limit: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        raw_token = (
            token
            if token is not None
            else str(getattr(settings, "github_token", "") or "")
        )
        raw_owner = (
            owner
            if owner is not None
            else str(getattr(settings, "github_owner", "") or "")
        )
        raw_owner_type = (
            owner_type
            if owner_type is not None
            else str(getattr(settings, "github_owner_type", "auto") or "auto")
        )
        raw_api_base = (
            api_base
            if api_base is not None
            else str(getattr(settings, "github_api_base", "https://api.github.com") or "")
        )

        self.token = raw_token.strip()
        self.owner = raw_owner.strip()
        normalized_owner_type = raw_owner_type.strip().lower()
        self.owner_type: OwnerType = (
            normalized_owner_type
            if normalized_owner_type in {"auto", "org", "user"}
            else "auto"
        )  # type: ignore[assignment]
        self.base_url = (raw_api_base or "https://api.github.com").rstrip("/")
        self._base_scheme = (urlparse(self.base_url).scheme or "https").lower()

        if repo_filter_regex is not None:
            self._repo_filter = re.compile(repo_filter_regex)
        elif settings is not None:
            self._repo_filter = settings.compiled_repo_filter
        else:
            self._repo_filter = re.compile(".*")

        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.max_inline_retry_sleep = max_inline_retry_sleep
        self.on_rate_limit = on_rate_limit

        self._resolved_owner_type: Literal["org", "user"] | None = None
        self._authenticated_login: str | None = None
        self._authenticated_login_checked: bool = False
        self._authenticated_login_forbidden: bool = False
        self.last_discovery_complete: bool = True
        self.last_discovery_warning: str | None = None

        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        timeout = httpx.Timeout(connect=10.0, read=30.0, write=15.0, pool=10.0)
        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        # Separate client with NO Authorization header for signed log blob redirects.
        # Redirects are followed manually with scheme and hop limits (PB-020).
        self._blob_client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            follow_redirects=False,
            transport=blob_transport or transport,
        )
        # Bounded in-memory cache of workflow identifiers -> canonical display names,
        # populated whenever _list_workflows runs so dispatch toasts can resolve names
        # server-side without trusting client-submitted labels or adding extra API calls.
        self._workflow_names: dict[str, dict[str, str]] = {}
        self._max_workflow_name_cache_repos = 1000
        # Names as shown in the trigger modal for a specific branch (the workflow file's
        # `name:` on that ref), which can differ from the API name taken from the default
        # branch. Keyed by (repo_key, branch); bounded like _workflow_names.
        self._branch_workflow_names: dict[tuple[str, str], dict[str, str]] = {}

    async def aclose(self) -> None:
        """Close underlying HTTPX clients."""
        await self._client.aclose()
        await self._blob_client.aclose()

    async def __aenter__(self) -> GitHubProvider:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _build_url(self, url_or_path: str) -> str:
        parsed = urlparse(url_or_path)
        if parsed.scheme or url_or_path.startswith("//"):
            try:
                return validate_same_api_url(url_or_path, self.base_url)
            except ValueError as exc:
                raise GitHubAPIError(str(exc)) from exc
        path = url_or_path if url_or_path.startswith("/") else f"/{url_or_path}"
        return f"{self.base_url}{path}"

    @staticmethod
    def _parse_json_object(response: httpx.Response, context: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubAPIError(
                f"Malformed JSON in {context} response: {exc}",
                status_code=response.status_code,
            ) from exc
        if not isinstance(payload, dict):
            raise GitHubAPIError(
                f"Unexpected {context} response: expected JSON object, "
                f"got {type(payload).__name__}.",
                status_code=response.status_code,
            )
        return payload

    @staticmethod
    def _parse_json_list(response: httpx.Response, context: str) -> list[Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubAPIError(
                f"Malformed JSON in {context} response: {exc}",
                status_code=response.status_code,
            ) from exc
        if not isinstance(payload, list):
            raise GitHubAPIError(
                f"Unexpected {context} response: expected JSON list, "
                f"got {type(payload).__name__}.",
                status_code=response.status_code,
            )
        return payload

    @staticmethod
    def _is_rate_limit_response(response: httpx.Response) -> bool:
        if response.status_code == 429:
            return True
        if response.status_code == 403:
            if response.headers.get("X-RateLimit-Remaining") == "0":
                return True
            if response.headers.get("Retry-After") is not None:
                return True
            detail = ""
            try:
                err_json = response.json()
                if isinstance(err_json, dict) and isinstance(err_json.get("message"), str):
                    detail = err_json["message"]
            except ValueError:
                pass
            if not detail:
                detail = response.text[:512]
            lowered = detail.lower()
            if any(marker in lowered for marker in _SECONDARY_RATE_LIMIT_MARKERS):
                return True
        return False

    @staticmethod
    def _compute_rate_limit_delay(response: httpx.Response, fallback: float) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            stripped = retry_after.strip()
            try:
                parsed = float(stripped)
                if math.isfinite(parsed) and parsed >= 0:
                    return min(parsed, MAX_RATE_LIMIT_WINDOW_SECONDS)
            except ValueError:
                try:
                    parsed_dt = parsedate_to_datetime(stripped)
                    if parsed_dt.tzinfo is None:
                        parsed_dt = parsed_dt.replace(tzinfo=UTC)
                    delta = (parsed_dt - datetime.now(UTC)).total_seconds()
                    if math.isfinite(delta):
                        return min(max(delta, 0.0), MAX_RATE_LIMIT_WINDOW_SECONDS)
                except (TypeError, ValueError, OverflowError):
                    pass

        remaining = response.headers.get("X-RateLimit-Remaining")
        if remaining in {None, "0"}:
            reset_raw = response.headers.get("X-RateLimit-Reset")
            if reset_raw:
                try:
                    reset_ts = float(reset_raw)
                    if math.isfinite(reset_ts):
                        delta = reset_ts - time.time()
                        if delta > 0:
                            return min(delta, MAX_RATE_LIMIT_WINDOW_SECONDS)
                except ValueError:
                    pass

        return max(fallback, MIN_RATE_LIMIT_FALLBACK_SECONDS)

    async def _request(
        self,
        method: str,
        url_or_path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
        allow_statuses: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        url = self._build_url(url_or_path)
        is_idempotent = method.upper() in _IDEMPOTENT_METHODS
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    follow_redirects=follow_redirects,
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if is_idempotent and attempt < self.max_retries:
                    delay = self.base_backoff * (2**attempt)
                    logger.warning(
                        "GitHub network error on %s %s (%s); retrying in %.1fs",
                        method,
                        url,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise GitHubAPIError(f"Network error contacting GitHub: {exc}") from exc

            if response.status_code in allow_statuses:
                return response

            if self._is_rate_limit_response(response):
                delay = self._compute_rate_limit_delay(
                    response,
                    max(self.base_backoff * (2**attempt), MIN_RATE_LIMIT_FALLBACK_SECONDS),
                )
                if self.on_rate_limit is not None:
                    await self.on_rate_limit(delay)
                if (
                    is_idempotent
                    and attempt < self.max_retries
                    and delay <= self.max_inline_retry_sleep
                ):
                    logger.warning(
                        "GitHub rate limit (%s) on %s %s; backing off %.1fs",
                        response.status_code,
                        method,
                        url,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise GitHubRateLimitError(
                    f"GitHub API rate limit exceeded ({response.status_code}).",
                    status_code=response.status_code,
                    retry_after=delay,
                )

            if (
                is_idempotent
                and response.status_code in {502, 503, 504}
                and attempt < self.max_retries
            ):
                delay = self.base_backoff * (2**attempt)
                logger.warning(
                    "GitHub transient %s on %s %s; retrying in %.1fs",
                    response.status_code,
                    method,
                    url,
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            if response.status_code == 404:
                raise GitHubNotFoundError(
                    f"Resource not found: {url}",
                    status_code=404,
                )

            if response.is_error:
                detail = response.text[:300]
                try:
                    err_json = response.json()
                    if isinstance(err_json, dict) and err_json.get("message"):
                        detail = str(err_json["message"])
                except ValueError:
                    pass
                raise GitHubAPIError(
                    f"GitHub API error {response.status_code}: {detail}",
                    status_code=response.status_code,
                )

            return response

        raise GitHubAPIError(f"Request failed after retries: {last_exc}")

    def _owner_and_slug(self, repo: Repository) -> tuple[str, str]:
        owner = repo.owner.strip()
        if not owner and "/" in repo.full_name:
            owner = repo.full_name.split("/", 1)[0].strip()
        if not owner:
            owner = self.owner
        slug = repo.slug.strip()
        if not owner or not slug:
            raise GitHubAPIError(
                f"Cannot determine GitHub owner/repo for repository '{repo.repo_key}'.",
                status_code=400,
            )
        return owner, slug

    async def _resolve_owner_type(self) -> Literal["org", "user"]:
        if self.owner_type in {"org", "user"}:
            return self.owner_type
        if self._resolved_owner_type is not None:
            return self._resolved_owner_type

        response = await self._request("GET", f"/users/{quote(self.owner, safe='')}")
        payload = self._parse_json_object(response, f"GitHub owner '{self.owner}'")
        owner_type = payload.get("type")
        if not isinstance(owner_type, str) or owner_type.lower() not in {"organization", "user"}:
            raise GitHubAPIError(
                f"Unexpected GitHub owner type for '{self.owner}': {owner_type!r}."
            )
        resolved: Literal["org", "user"] = (
            "org" if owner_type.lower() == "organization" else "user"
        )
        self._resolved_owner_type = resolved
        return resolved

    async def _get_authenticated_login(self) -> str | None:
        if self._authenticated_login_checked:
            return self._authenticated_login
        if not self.token:
            self._authenticated_login = None
            self._authenticated_login_checked = True
            self._authenticated_login_forbidden = False
            return None

        try:
            response = await self._request("GET", "/user")
        except GitHubAPIError as exc:
            # A non-rate-limit 403 (e.g. token temporarily or currently lacking /user access)
            # falls back to /users/{owner}/repos while marking discovery incomplete so cached
            # private repositories are preserved. Do not cache the failure permanently so
            # subsequent discovery cycles recover automatically once access is restored.
            if exc.status_code == 403 and not isinstance(exc, ProviderRateLimitError):
                self._authenticated_login = None
                self._authenticated_login_forbidden = True
                return None
            # Propagate rate limits, 401s, 5xx, and network errors without caching failure so
            # discovery aborts rather than pruning private repositories from a partial list.
            raise

        payload = self._parse_json_object(response, "GitHub /user")

        login = payload.get("login")
        self._authenticated_login = str(login).strip() if login else None
        self._authenticated_login_forbidden = False
        if self._authenticated_login:
            self._authenticated_login_checked = True
        return self._authenticated_login

    async def list_repositories(self, max_pages: int = 50) -> list[Repository]:
        """Discover accessible GitHub repositories, applying `REPO_FILTER_REGEX`."""
        self.last_discovery_complete = False
        self.last_discovery_warning = None
        discovery_complete = True
        incomplete_reasons: list[str] = []
        filter_by_owner_login: str | None = None

        if not self.owner:
            next_url: str | None = "/user/repos"
            params: dict[str, Any] | None = {"per_page": 100, "sort": "updated"}
        else:
            effective_type = await self._resolve_owner_type()
            if effective_type == "org":
                next_url = f"/orgs/{quote(self.owner, safe='')}/repos"
                params = {"per_page": 100}
            else:
                auth_login = await self._get_authenticated_login()
                if auth_login and auth_login.lower() == self.owner.lower():
                    next_url = "/user/repos"
                    params = {"per_page": 100, "affiliation": "owner", "sort": "updated"}
                    filter_by_owner_login = self.owner.lower()
                else:
                    next_url = f"/users/{quote(self.owner, safe='')}/repos"
                    params = {"per_page": 100}
                    if self._authenticated_login_forbidden or (self.token and not auth_login):
                        discovery_complete = False
                        incomplete_reasons.append(
                            "fell back to public-only repository discovery because /user "
                            "could not be verified"
                        )

        repos: list[Repository] = []
        pages = 0

        while next_url and pages < max_pages:
            response = await self._request("GET", next_url, params=params)
            payload = self._parse_json_list(response, "GitHub repository discovery")
            pages += 1

            for item in payload:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise GitHubAPIError("Invalid repository in GitHub discovery response.")
                slug = item["name"].strip()
                owner_obj = item.get("owner")
                if not isinstance(owner_obj, dict) or not isinstance(owner_obj.get("login"), str):
                    raise GitHubAPIError("Invalid repository owner in GitHub discovery response.")
                owner_login = owner_obj["login"].strip()
                full_name_value = item.get("full_name")
                if full_name_value is not None and not isinstance(full_name_value, str):
                    raise GitHubAPIError("Invalid repository full name in GitHub discovery.")
                full_name = (full_name_value or "").strip()
                if not full_name and owner_login and slug:
                    full_name = f"{owner_login}/{slug}"
                if not slug or not owner_login:
                    raise GitHubAPIError("Missing repository name or owner in GitHub discovery.")
                if full_name.lower() != f"{owner_login}/{slug}".lower():
                    raise GitHubAPIError("Inconsistent repository identity in GitHub discovery.")

                if filter_by_owner_login and owner_login.lower() != filter_by_owner_login:
                    continue

                if not (
                    self._repo_filter.search(slug)
                    or (full_name and self._repo_filter.search(full_name))
                ):
                    continue

                html_url = str(item.get("html_url") or f"https://github.com/{full_name}")
                repos.append(
                    Repository(
                        provider=ProviderType.GITHUB,
                        repo_key=make_repo_key(ProviderType.GITHUB, slug, full_name),
                        owner=owner_login,
                        slug=slug,
                        uuid=str(item.get("node_id") or item.get("id") or ""),
                        name=slug,
                        full_name=full_name,
                        mainbranch=str(item.get("default_branch") or "main"),
                        web_url=html_url,
                    )
                )

            next_url = parse_link_next(response.headers.get("Link"))
            params = None

        if next_url is not None:
            discovery_complete = False
            incomplete_reasons.append(f"pagination truncated at {max_pages} pages")

        self.last_discovery_complete = discovery_complete
        self.last_discovery_warning = (
            "Repository discovery incomplete ("
            + "; ".join(incomplete_reasons)
            + "); cached repositories were not pruned."
            if incomplete_reasons
            else None
        )
        return repos

    async def _list_workflows(self, repo: Repository, max_pages: int = 10) -> list[dict[str, Any]]:
        owner, slug = self._owner_and_slug(repo)
        next_url: str | None = (
            f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}/actions/workflows"
        )
        params: dict[str, Any] | None = {"per_page": 100}
        workflows: list[dict[str, Any]] = []
        pages = 0

        while next_url and pages < max_pages:
            response = await self._request("GET", next_url, params=params)
            payload = self._parse_json_object(response, "GitHub workflows")
            raw_workflows = payload.get("workflows", [])
            if not isinstance(raw_workflows, list):
                raise GitHubAPIError(
                    "Unexpected GitHub workflows response: 'workflows' must be a JSON list.",
                    status_code=response.status_code,
                )
            pages += 1
            for item in raw_workflows:
                if isinstance(item, dict):
                    workflows.append(item)
            next_url = parse_link_next(response.headers.get("Link"))
            params = None

        if next_url is not None:
            logger.info(
                "GitHub workflows listing for %s truncated at %d pages (%d workflows fetched).",
                repo.repo_key,
                max_pages,
                len(workflows),
            )

        self._cache_workflow_names(repo.repo_key, workflows, replace=next_url is None)
        return workflows

    def _cache_workflow_names(
        self,
        repo_key: str,
        workflows: list[dict[str, Any]],
        *,
        replace: bool = True,
    ) -> None:
        names: dict[str, str] = {}
        for wf in workflows:
            raw_name = wf.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            name = raw_name.strip()
            wf_id = wf.get("id")
            if wf_id is not None:
                names[str(wf_id)] = name
            wf_path = wf.get("path")
            if isinstance(wf_path, str) and wf_path.strip():
                cleaned_path = wf_path.strip()
                names[cleaned_path] = name
                basename = cleaned_path.rsplit("/", 1)[-1]
                if basename:
                    names[basename] = name
        existing = self._workflow_names.pop(repo_key, None)
        if existing is None and len(self._workflow_names) >= self._max_workflow_name_cache_repos:
            self._workflow_names.pop(next(iter(self._workflow_names)))
        if not replace and existing is not None:
            merged = dict(existing)
            merged.update(names)
            self._workflow_names[repo_key] = merged
        else:
            self._workflow_names[repo_key] = names

    def _cache_branch_workflow_names(
        self,
        repo_key: str,
        branch: str,
        defs: list[CustomPipelineDef],
    ) -> None:
        names: dict[str, str] = {}
        for wf_def in defs:
            if not wf_def.name:
                continue
            if wf_def.id:
                names[wf_def.id] = wf_def.name
            if wf_def.path:
                cleaned_path = wf_def.path.strip()
                names[cleaned_path] = wf_def.name
                basename = cleaned_path.rsplit("/", 1)[-1]
                if basename:
                    names[basename] = wf_def.name
        key = (repo_key, branch.strip())
        if (
            key not in self._branch_workflow_names
            and len(self._branch_workflow_names) >= self._max_workflow_name_cache_repos
        ):
            self._branch_workflow_names.pop(next(iter(self._branch_workflow_names)))
        self._branch_workflow_names.pop(key, None)
        self._branch_workflow_names[key] = names

    def get_cached_workflow_name(
        self,
        repo_key: str,
        workflow_id: str,
        branch: str | None = None,
    ) -> str | None:
        """Return a cached display name for ``workflow_id`` without network I/O.

        When ``branch`` is given, prefer the name the trigger modal showed for that branch,
        falling back to the canonical API name.
        """
        cleaned = workflow_id.strip()
        if not cleaned:
            return None
        if branch:
            branch_names = self._branch_workflow_names.get((repo_key, branch.strip()), {})
            if cleaned in branch_names:
                return branch_names[cleaned]
        return self._workflow_names.get(repo_key, {}).get(cleaned)

    async def probe_has_pipelines(self, repo: Repository) -> bool:
        """Return True if the repository has at least one active GitHub Actions workflow."""
        try:
            workflows = await self._list_workflows(repo, max_pages=2)
        except GitHubNotFoundError:
            return False
        return any(str(wf.get("state") or "").lower() == "active" for wf in workflows)

    async def list_pipelines(self, repo: Repository, limit: int = 10) -> list[PipelineRun]:
        """Fetch recent GitHub Actions workflow runs for a repository."""
        owner, slug = self._owner_and_slug(repo)
        path = f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}/actions/runs"
        per_page = max(1, min(limit, 100))
        response = await self._request("GET", path, params={"per_page": per_page})
        payload = self._parse_json_object(response, "GitHub workflow runs")
        raw_runs = payload.get("workflow_runs", [])
        if not isinstance(raw_runs, list):
            raise GitHubAPIError(
                "Unexpected GitHub workflow runs response: 'workflow_runs' must be a JSON list.",
                status_code=response.status_code,
            )
        return [
            parse_workflow_run_payload(repo, item)
            for item in raw_runs
            if isinstance(item, dict)
        ]

    async def list_branches(
        self,
        repo: Repository,
        per_page: int = 100,
        max_pages: int = 4,
    ) -> list[str]:
        """List branch names for a GitHub repository (capped at 4 pages / 400 branches)."""
        owner, slug = self._owner_and_slug(repo)
        next_url: str | None = f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}/branches"
        params: dict[str, Any] | None = {"per_page": per_page}
        branches: list[str] = []
        pages = 0

        while next_url and pages < max_pages:
            response = await self._request("GET", next_url, params=params)
            payload = self._parse_json_list(response, "GitHub branches")
            pages += 1
            for item in payload:
                name = item.get("name") if isinstance(item, dict) else None
                if name:
                    branches.append(str(name))
            next_url = parse_link_next(response.headers.get("Link"))
            params = None

        if next_url is not None:
            logger.info(
                "GitHub branch listing for %s truncated at %d pages (%d branches fetched).",
                repo.repo_key,
                max_pages,
                len(branches),
            )

        return branches

    async def _fetch_file_text(self, repo: Repository, file_path: str, ref: str) -> str | None:
        owner, slug = self._owner_and_slug(repo)
        encoded_path = quote(file_path.lstrip("/"), safe="/")
        api_path = f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}/contents/{encoded_path}"
        try:
            response = await self._request("GET", api_path, params={"ref": ref})
        except GitHubNotFoundError:
            return None

        payload = self._parse_json_object(response, f"GitHub file contents for '{file_path}'")

        encoding = str(payload.get("encoding") or "").strip().lower()
        if encoding == "none":
            raise GitHubAPIError(
                f"Workflow file '{file_path}' exceeds GitHub Contents API inline size limit "
                "(encoding='none').",
                status_code=response.status_code,
            )

        raw_content = payload.get("content")
        if not isinstance(raw_content, str):
            raise GitHubAPIError(
                f"Unexpected GitHub contents response for '{file_path}': missing string 'content'.",
                status_code=response.status_code,
            )

        if encoding == "base64":
            compact = "".join(raw_content.split())
            try:
                decoded = base64.b64decode(compact, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise GitHubAPIError(
                    f"Malformed base64 content for '{file_path}': {exc}",
                    status_code=response.status_code,
                ) from exc
            return decoded.decode("utf-8", errors="replace")
        return raw_content

    async def get_trigger_metadata(
        self,
        repo: Repository,
        branch: str,
    ) -> tuple[ParsedPipelinesYaml, str | None]:
        """Load active `workflow_dispatch`-enabled workflows and their inputs for a branch."""
        workflows = await self._list_workflows(repo)

        active_workflows = [
            wf
            for wf in workflows
            if str(wf.get("state") or "").lower() == "active" and wf.get("path")
        ]

        custom_defs: list[CustomPipelineDef] = []
        workflow_errors: list[str] = []
        fetch_failures = 0

        for wf in active_workflows:
            wf_path = str(wf.get("path") or "")
            wf_id = str(wf.get("id") or wf_path)
            wf_name = str(wf.get("name") or "")

            try:
                raw_yaml = await self._fetch_file_text(repo, wf_path, ref=branch)
            except ProviderRateLimitError:
                raise
            except ProviderAPIError as exc:
                logger.warning(
                    "Failed to fetch workflow file %s@%s for %s: %s",
                    wf_path,
                    branch,
                    repo.repo_key,
                    exc.message,
                )
                workflow_errors.append(f"{wf_path}: {exc.message}")
                fetch_failures += 1
                continue

            if raw_yaml is None:
                continue

            parsed = await asyncio.to_thread(
                parse_github_workflow_yaml,
                raw_yaml,
                workflow_path=wf_path,
                fallback_name=wf_name,
            )
            if parsed.parse_error:
                workflow_errors.append(f"{wf_path}: {parsed.parse_error}")
                continue

            if parsed.has_workflow_dispatch:
                custom_defs.append(
                    CustomPipelineDef(
                        name=parsed.name or wf_name or wf_path,
                        id=wf_id,
                        path=wf_path,
                        variables=parsed.inputs,
                    )
                )

        error_msg = "; ".join(workflow_errors) if workflow_errors else None
        if active_workflows and fetch_failures == len(active_workflows):
            # Nothing could be inspected, so "no dispatchable workflows" would be misleading;
            # callers treat ProviderAPIError as unavailable metadata.
            raise GitHubAPIError(f"Unable to load any workflow file: {error_msg}")
        self._cache_branch_workflow_names(repo.repo_key, branch, custom_defs)
        return (
            ParsedPipelinesYaml(
                has_default=False,
                custom=custom_defs,
                parse_error=error_msg,
            ),
            error_msg,
        )

    async def trigger_pipeline(
        self,
        repo: Repository,
        request: TriggerPipelineRequest,
    ) -> PipelineRun | None:
        """Dispatch a GitHub Actions `workflow_dispatch` workflow (asynchronous 204)."""
        raw_workflow_id = (request.custom_pipeline or "").strip()
        if not raw_workflow_id:
            raise GitHubAPIError(
                "A workflow must be selected to trigger GitHub Actions.",
                status_code=400,
            )
        workflow_id = _validate_github_workflow_id(raw_workflow_id)

        owner, slug = self._owner_and_slug(repo)
        path = (
            f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}"
            f"/actions/workflows/{quote(workflow_id, safe='')}/dispatches"
        )
        inputs = {
            var.key.strip(): var.value
            for var in request.variables
            if var.key.strip()
        }
        body: dict[str, Any] = {"ref": request.branch}
        if inputs:
            body["inputs"] = inputs

        await self._request("POST", path, json_body=body)
        return None

    async def rerun_pipeline(
        self,
        repo: Repository,
        target_run: PipelineRun | None,
    ) -> PipelineRun | None:
        """Trigger a native GitHub Actions workflow run re-run."""
        if target_run is None:
            raise GitHubAPIError(
                "No previous workflow run available to re-run.",
                status_code=400,
            )

        run_id = _extract_github_run_id(target_run.uuid)
        owner, slug = self._owner_and_slug(repo)
        path = (
            f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}"
            f"/actions/runs/{quote(run_id, safe='')}/rerun"
        )
        await self._request("POST", path)
        return None

    async def list_steps(
        self,
        repo: Repository,
        pipeline_uuid: str,
        max_pages: int = 10,
    ) -> list[PipelineStep]:
        """List jobs belonging to a GitHub Actions workflow run."""
        run_id = _extract_github_run_id(pipeline_uuid)
        owner, slug = self._owner_and_slug(repo)
        next_url: str | None = (
            f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}"
            f"/actions/runs/{quote(run_id, safe='')}/jobs"
        )
        params: dict[str, Any] | None = {"per_page": 100}
        steps: list[PipelineStep] = []
        pages = 0

        while next_url and pages < max_pages:
            response = await self._request("GET", next_url, params=params)
            payload = self._parse_json_object(response, "GitHub workflow jobs")
            raw_jobs = payload.get("jobs", [])
            if not isinstance(raw_jobs, list):
                raise GitHubAPIError(
                    "Unexpected GitHub workflow jobs response: 'jobs' must be a JSON list.",
                    status_code=response.status_code,
                )
            pages += 1
            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                job_status = item.get("status")
                job_conclusion = item.get("conclusion")
                if job_status is not None and not isinstance(job_status, str):
                    raise GitHubAPIError(
                        f"Invalid GitHub job status: {job_status!r}", status_code=502
                    )
                if job_conclusion is not None and not isinstance(job_conclusion, str):
                    raise GitHubAPIError(
                        f"Invalid GitHub job conclusion: {job_conclusion!r}", status_code=502
                    )
                status, raw_state, raw_result = normalize_github_status(
                    job_status,
                    job_conclusion,
                )
                started_at = item.get("started_at")
                completed_at = item.get("completed_at")
                try:
                    steps.append(
                        PipelineStep(
                            uuid=str(item.get("id") or ""),
                            name=str(item.get("name") or f"Job {len(steps) + 1}"),
                            status=status,
                            raw_state=raw_state,
                            raw_result=raw_result,
                            duration_seconds=_compute_duration_seconds(started_at, completed_at),
                            started_on=started_at,
                            completed_on=completed_at,
                        )
                    )
                except ValidationError as exc:
                    raise GitHubAPIError(
                        f"Malformed GitHub job payload: {exc}", status_code=502
                    ) from exc
            next_url = parse_link_next(response.headers.get("Link"))
            params = None

        if next_url is not None:
            logger.info(
                "GitHub jobs listing for %s run %s truncated at %d pages (%d jobs fetched).",
                repo.repo_key,
                run_id,
                max_pages,
                len(steps),
            )

        return steps

    async def _download_blob_log(self, initial_url: str, *, max_bytes: int) -> str:
        """Stream a job log from a signed blob URL with strict scheme/hop checks and tail cap."""
        allowed_schemes = {"https"} if self._base_scheme == "https" else {"https", "http"}
        current_url = initial_url

        for hop in range(_MAX_LOG_REDIRECTS + 1):
            parsed = urlparse(current_url)
            scheme = (parsed.scheme or "").lower()
            if scheme not in allowed_schemes or not parsed.hostname:
                raise GitHubAPIError(
                    f"Refusing to follow disallowed log redirect scheme: {scheme or '<empty>'}"
                )
            if parsed.username is not None or parsed.password is not None:
                raise GitHubAPIError("Refusing to follow log redirect URL containing credentials.")

            try:
                async with self._blob_client.stream("GET", current_url) as blob_response:
                    if blob_response.status_code in {301, 302, 303, 307, 308}:
                        location = blob_response.headers.get("Location")
                        if not location:
                            return ""
                        if hop >= _MAX_LOG_REDIRECTS:
                            raise GitHubAPIError(
                                "Too many redirects downloading GitHub job logs."
                            )
                        current_url = urljoin(str(blob_response.url), location)
                        continue

                    if blob_response.status_code in {404, 410}:
                        return ""
                    if 300 <= blob_response.status_code < 400:
                        raise GitHubAPIError(
                            f"Unexpected redirect status {blob_response.status_code} "
                            "downloading GitHub job logs.",
                            status_code=blob_response.status_code,
                        )
                    if blob_response.is_error:
                        raise GitHubAPIError(
                            f"GitHub log download error {blob_response.status_code}",
                            status_code=blob_response.status_code,
                        )

                    tail_buf = StreamingLogTailBuffer(max_bytes)
                    async for chunk in blob_response.aiter_bytes(
                        chunk_size=_LOG_STREAM_CHUNK_SIZE
                    ):
                        tail_buf.feed(chunk)
                    return tail_buf.finish()
            except httpx.HTTPError as exc:
                raise GitHubAPIError(f"Network error downloading GitHub job logs: {exc}") from exc

        raise GitHubAPIError("Too many redirects downloading GitHub job logs.")

    async def get_step_log(
        self,
        repo: Repository,
        pipeline_uuid: str,
        step_uuid: str,
        max_bytes: int = 512_000,
    ) -> str:
        """Fetch ANSI-stripped terminal log output for a GitHub Actions job.

        - `301`/`308` permanent redirects targeting the same normalized API origin/path prefix
          (e.g. renamed repositories) are followed with `_client` (retaining auth, up to 3 hops).
        - `302`/`307` redirects to signed blob storage are resolved via `urljoin` and streamed
          with `_blob_client` (no `Authorization` header, `follow_redirects=False`, manual hop
          and scheme checks) into a memory-bounded rolling tail buffer.
        """
        _ = pipeline_uuid  # Job logs are addressed directly by job ID in GitHub Actions.
        job_id = _extract_github_job_id(step_uuid)
        owner, slug = self._owner_and_slug(repo)
        current_url: str = (
            f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}"
            f"/actions/jobs/{quote(job_id, safe='')}/logs"
        )

        for hop in range(_MAX_LOG_REDIRECTS + 1):
            try:
                response = await self._request(
                    "GET",
                    current_url,
                    follow_redirects=False,
                    allow_statuses=frozenset({301, 302, 307, 308, 410}),
                )
            except GitHubNotFoundError:
                return ""

            if response.status_code == 410:
                return ""

            if response.status_code in {301, 308}:
                location = response.headers.get("Location")
                if not location:
                    return ""
                if hop >= _MAX_LOG_REDIRECTS:
                    raise GitHubAPIError("Too many redirects fetching GitHub job logs.")
                resolved = urljoin(str(response.url), location)
                try:
                    current_url = validate_same_api_url(
                        resolved,
                        self.base_url,
                        context=f"{response.status_code} log redirect",
                    )
                except ValueError as exc:
                    raise GitHubAPIError(str(exc)) from exc
                continue

            if response.status_code in {302, 307}:
                location = response.headers.get("Location")
                if not location:
                    return ""
                blob_url = urljoin(str(response.url), location)
                return await self._download_blob_log(blob_url, max_bytes=max_bytes)

            if 300 <= response.status_code < 400:
                raise GitHubAPIError(
                    f"Unexpected redirect status {response.status_code} fetching GitHub job logs.",
                    status_code=response.status_code,
                )

            text = strip_ansi(response.text)
            return truncate_log_tail(text, max_bytes)

        raise GitHubAPIError("Too many redirects fetching GitHub job logs.")
