"""Async Bitbucket Cloud REST API v2.0 client with pagination and 429 backoff."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx

from app.config import Settings
from app.models import (
    PipelineRun,
    PipelineStatus,
    PipelineStep,
    ProviderType,
    Repository,
    TriggerVariableInput,
    make_repo_key,
)
from app.providers.base import (
    USER_AGENT,
    ProviderAPIError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    StreamingLogTailBuffer,
    validate_same_api_url,
)

logger = logging.getLogger(__name__)
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

MIN_RATE_LIMIT_FALLBACK_SECONDS = 60.0
MAX_RATE_LIMIT_WINDOW_SECONDS = 86_400.0
MAX_INLINE_RETRY_SLEEP_SECONDS = 5.0


# What the step log request accepts (PB-057). Bitbucket serves logs as binary.
_STEP_LOG_ACCEPT = "application/octet-stream, text/plain;q=0.9, */*;q=0.8"
# Bitbucket answers the step log request with a redirect to log storage (S3). Storage is
# fetched without credentials, over https, through at most this many redirects (PB-058).
_MAX_LOG_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_LOG_STREAM_CHUNK_SIZE = 65_536


class BitbucketAPIError(ProviderAPIError):
    """Base error raised when Bitbucket Cloud API returns an unexpected response."""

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
            provider=ProviderType.BITBUCKET,
        )


class BitbucketRateLimitError(BitbucketAPIError, ProviderRateLimitError):
    """Raised when Bitbucket Cloud responds with HTTP 429 after retries are exhausted."""


class BitbucketNotFoundError(BitbucketAPIError, ProviderNotFoundError):
    """Raised when a requested Bitbucket resource returns HTTP 404."""


def _validate_path_segment(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned:
        raise BitbucketAPIError(f"Invalid Bitbucket {label}.", status_code=400)
    return cleaned


def normalize_bitbucket_status(
    state: dict[str, Any] | None,
) -> tuple[PipelineStatus, str, str | None, str | None]:
    """Normalize Bitbucket nested state/result/stage payloads into PipelineStatus."""
    state = state or {}
    raw_state = str(state.get("name") or "").upper()
    raw_result_val = (state.get("result") or {}).get("name")
    raw_stage_val = (state.get("stage") or {}).get("name")
    raw_result = str(raw_result_val).upper() if raw_result_val else None
    raw_stage = str(raw_stage_val).upper() if raw_stage_val else None

    if raw_state == "COMPLETED" and raw_result:
        try:
            return PipelineStatus(raw_result), raw_state, raw_result, raw_stage
        except ValueError:
            return PipelineStatus.UNKNOWN, raw_state, raw_result, raw_stage

    if raw_state == "IN_PROGRESS":
        if raw_stage in {"PAUSED", "HALTED"}:
            return PipelineStatus.PAUSED, raw_state, raw_result, raw_stage
        return PipelineStatus.IN_PROGRESS, raw_state, raw_result, raw_stage

    if raw_state in {"PENDING", "NOT_RUN", "READY"}:
        return PipelineStatus.PENDING, raw_state, raw_result, raw_stage

    if raw_state in {"PAUSED", "HALTED"}:
        return PipelineStatus.PAUSED, raw_state, raw_result, raw_stage

    if raw_state == "STOPPED":
        return PipelineStatus.STOPPED, raw_state, raw_result, raw_stage

    candidate = raw_result or raw_state
    try:
        return PipelineStatus(candidate), raw_state, raw_result, raw_stage
    except ValueError:
        return PipelineStatus.UNKNOWN, raw_state, raw_result, raw_stage


def parse_pipeline_payload(repo_slug: str, payload: dict[str, Any]) -> PipelineRun:
    """Convert a Bitbucket pipeline JSON object into a PipelineRun model."""
    status, raw_state, raw_result, raw_stage = normalize_bitbucket_status(payload.get("state"))
    target = payload.get("target") or {}
    selector = target.get("selector") or {}
    commit = target.get("commit") or {}
    creator = payload.get("creator") or {}

    return PipelineRun(
        uuid=str(payload.get("uuid") or ""),
        provider=ProviderType.BITBUCKET,
        repo_key=make_repo_key(ProviderType.BITBUCKET, repo_slug),
        repo_slug=repo_slug,
        build_number=int(payload.get("build_number") or 0),
        status=status,
        raw_state=raw_state,
        raw_result=raw_result,
        raw_stage=raw_stage,
        ref_type=target.get("ref_type"),
        ref_name=target.get("ref_name"),
        selector_type=selector.get("type"),
        selector_pattern=selector.get("pattern"),
        commit_hash=commit.get("hash"),
        commit_message=commit.get("message"),
        creator_name=creator.get("display_name") or creator.get("nickname"),
        created_on=payload.get("created_on"),
        completed_on=payload.get("completed_on"),
        duration_seconds=payload.get("duration_in_seconds"),
        target_json=json.dumps(target) if target else None,
    )


class BitbucketClient:
    """Async HTTPX client for Bitbucket Cloud REST API v2.0."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 3,
        base_backoff: float = 1.0,
        max_inline_retry_sleep: float = MAX_INLINE_RETRY_SLEEP_SECONDS,
        on_rate_limit: Callable[[float], Awaitable[None]] | None = None,
        log_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.base_url = settings.bitbucket_api_base
        self.workspace = settings.bitbucket_workspace
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.max_inline_retry_sleep = max_inline_retry_sleep
        self.on_rate_limit = on_rate_limit

        self._client = httpx.AsyncClient(
            headers={
                "Authorization": settings.bitbucket_auth_header(),
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=15.0, pool=10.0),
            follow_redirects=True,
            transport=transport,
        )
        # Step logs are downloaded from log storage with no Authorization header, and its
        # redirects are followed by hand with scheme and hop checks (PB-058).
        self._log_client = httpx.AsyncClient(
            headers={"Accept": _STEP_LOG_ACCEPT, "User-Agent": USER_AGENT},
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=15.0, pool=10.0),
            follow_redirects=False,
            transport=log_transport or transport,
        )
        self.last_discovery_complete: bool = True
        self.last_discovery_warning: str | None = None

    async def aclose(self) -> None:
        """Close the underlying httpx clients."""
        try:
            await self._client.aclose()
        finally:
            await self._log_client.aclose()

    async def __aenter__(self) -> BitbucketClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _build_url(self, url_or_path: str) -> str:
        parsed = urlparse(url_or_path)
        if parsed.scheme or url_or_path.startswith("//"):
            try:
                return validate_same_api_url(url_or_path, self.base_url)
            except ValueError as exc:
                raise BitbucketAPIError(str(exc)) from exc
        path = url_or_path if url_or_path.startswith("/") else f"/{url_or_path}"
        return f"{self.base_url}{path}"

    @staticmethod
    def _parse_retry_after(response: httpx.Response, fallback: float) -> float:
        raw = response.headers.get("Retry-After")
        if raw:
            stripped = raw.strip()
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
                        "Bitbucket network error on %s %s (%s); retrying in %.1fs",
                        method,
                        url,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise BitbucketAPIError(f"Network error contacting Bitbucket: {exc}") from exc

            if response.status_code == 429:
                delay = self._parse_retry_after(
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
                        "Bitbucket 429 rate limit on %s %s; backing off %.1fs",
                        method,
                        url,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise BitbucketRateLimitError(
                    "Bitbucket API rate limit exceeded (429).",
                    status_code=429,
                    retry_after=delay,
                )

            if (
                is_idempotent
                and response.status_code in {502, 503, 504}
                and attempt < self.max_retries
            ):
                delay = self.base_backoff * (2**attempt)
                logger.warning(
                    "Bitbucket transient %s on %s %s; retrying in %.1fs",
                    response.status_code,
                    method,
                    url,
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            if response.status_code == 404:
                raise BitbucketNotFoundError(
                    f"Resource not found: {url}",
                    status_code=404,
                )

            if response.is_error:
                detail = response.text[:300]
                try:
                    err_json = response.json()
                    detail = err_json.get("error", {}).get("message", detail)
                except ValueError:
                    pass
                raise BitbucketAPIError(
                    f"Bitbucket API error {response.status_code}: {detail}",
                    status_code=response.status_code,
                )

            return response

        raise BitbucketAPIError(f"Request failed after retries: {last_exc}")

    async def list_repositories(self, max_pages: int = 50) -> list[Repository]:
        """List all repositories in the configured workspace, applying REPO_FILTER_REGEX."""
        self.last_discovery_complete = False
        self.last_discovery_warning = None
        repos: list[Repository] = []
        next_url: str | None = f"/repositories/{quote(self.workspace, safe='')}"
        params: dict[str, Any] | None = {"pagelen": 100}
        pattern = self.settings.compiled_repo_filter

        pages = 0
        while next_url and pages < max_pages:
            response = await self._request("GET", next_url, params=params)
            try:
                payload = response.json()
            except ValueError as exc:
                raise BitbucketAPIError(
                    f"Malformed JSON in Bitbucket repository discovery response: {exc}",
                    status_code=response.status_code,
                ) from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
                raise BitbucketAPIError(
                    "Unexpected Bitbucket repository discovery response: expected JSON object "
                    "with a 'values' list.",
                    status_code=response.status_code,
                )
            pages += 1

            for item in payload["values"]:
                if not isinstance(item, dict) or not isinstance(item.get("slug"), str):
                    raise BitbucketAPIError("Invalid repository in Bitbucket discovery response.")
                slug = item["slug"].strip()
                if not slug:
                    raise BitbucketAPIError("Missing repository slug in Bitbucket discovery.")
                if not pattern.search(slug):
                    continue
                mainbranch_obj = item.get("mainbranch") or {}
                links = item.get("links") or {}
                html_href = (links.get("html") or {}).get("href") or (
                    f"https://bitbucket.org/{self.workspace}/{slug}"
                )
                repos.append(
                    Repository(
                        provider=ProviderType.BITBUCKET,
                        repo_key=make_repo_key(ProviderType.BITBUCKET, slug),
                        owner=self.workspace,
                        slug=slug,
                        uuid=str(item.get("uuid") or ""),
                        name=str(item.get("name") or slug),
                        full_name=str(item.get("full_name") or f"{self.workspace}/{slug}"),
                        mainbranch=str(mainbranch_obj.get("name") or "main"),
                        web_url=str(html_href),
                    )
                )

            raw_next = payload.get("next")
            next_url = raw_next if isinstance(raw_next, str) and raw_next else None
            params = None  # Pagination 'next' URL already contains query params.

        if next_url is not None:
            self.last_discovery_complete = False
            self.last_discovery_warning = (
                f"Repository discovery incomplete (pagination truncated at {max_pages} pages); "
                "cached repositories were not pruned."
            )
        else:
            self.last_discovery_complete = True
            self.last_discovery_warning = None
        return repos

    async def list_pipelines(self, repo_slug: str, pagelen: int = 10) -> list[PipelineRun]:
        """Fetch the most recent pipelines for a repository."""
        ws = quote(self.workspace, safe="")
        slug = quote(repo_slug, safe="")
        path = f"/repositories/{ws}/{slug}/pipelines/"
        response = await self._request(
            "GET",
            path,
            params={"sort": "-created_on", "pagelen": pagelen},
        )
        payload = response.json()
        return [parse_pipeline_payload(repo_slug, item) for item in payload.get("values", [])]

    async def get_pipelines_yaml(self, repo_slug: str, ref: str = "HEAD") -> str | None:
        """Fetch raw bitbucket-pipelines.yml text for a branch or commit; return None on 404."""
        ws = quote(self.workspace, safe="")
        slug = quote(repo_slug, safe="")
        path = f"/repositories/{ws}/{slug}/src/{quote(ref, safe='')}/bitbucket-pipelines.yml"
        try:
            response = await self._request("GET", path, headers={"Accept": "text/plain"})
            return response.text
        except BitbucketNotFoundError:
            return None

    async def list_branches(
        self,
        repo_slug: str,
        pagelen: int = 50,
        max_pages: int = 4,
    ) -> list[str]:
        """List branch names for a repository."""
        branches: list[str] = []
        ws = quote(self.workspace, safe="")
        slug = quote(repo_slug, safe="")
        next_url: str | None = f"/repositories/{ws}/{slug}/refs/branches"
        params: dict[str, Any] | None = {"pagelen": pagelen}
        pages = 0

        while next_url and pages < max_pages:
            response = await self._request("GET", next_url, params=params)
            payload = response.json()
            pages += 1
            for item in payload.get("values", []):
                name = item.get("name")
                if name:
                    branches.append(str(name))
            next_url = payload.get("next")
            params = None

        return branches

    async def trigger_pipeline(
        self,
        repo_slug: str,
        branch: str,
        custom_pipeline: str | None = None,
        variables: list[TriggerVariableInput] | None = None,
    ) -> PipelineRun:
        """Trigger a default/branch or custom pipeline on a repository."""
        target: dict[str, Any] = {
            "ref_type": "branch",
            "type": "pipeline_ref_target",
            "ref_name": branch,
        }
        if custom_pipeline:
            target["selector"] = {
                "type": "custom",
                "pattern": custom_pipeline,
            }

        body: dict[str, Any] = {"target": target}
        if variables:
            cleaned = [
                {
                    "key": var.key.strip(),
                    "value": var.value,
                    "secured": bool(var.secured),
                }
                for var in variables
                if var.key.strip()
            ]
            if cleaned:
                body["variables"] = cleaned

        ws = quote(self.workspace, safe="")
        slug = quote(repo_slug, safe="")
        path = f"/repositories/{ws}/{slug}/pipelines/"
        response = await self._request("POST", path, json_body=body)
        return parse_pipeline_payload(repo_slug, response.json())

    async def list_pipeline_steps(self, repo_slug: str, pipeline_uuid: str) -> list[PipelineStep]:
        """Fetch steps for a specific pipeline execution."""
        validated_pipeline_uuid = _validate_path_segment(pipeline_uuid, "pipeline identifier")
        path = (
            f"/repositories/{quote(self.workspace, safe='')}/{quote(repo_slug, safe='')}"
            f"/pipelines/{quote(validated_pipeline_uuid, safe='')}/steps/"
        )
        response = await self._request("GET", path)
        payload = response.json()
        steps: list[PipelineStep] = []

        for idx, item in enumerate(payload.get("values", []), start=1):
            status, raw_state, raw_result, _ = normalize_bitbucket_status(item.get("state"))
            steps.append(
                PipelineStep(
                    uuid=str(item.get("uuid") or ""),
                    name=str(item.get("name") or f"Step {idx}"),
                    status=status,
                    raw_state=raw_state,
                    raw_result=raw_result,
                    duration_seconds=item.get("duration_in_seconds"),
                    started_on=item.get("started_on"),
                    completed_on=item.get("completed_on"),
                )
            )

        return steps

    async def get_step_log(
        self,
        repo_slug: str,
        pipeline_uuid: str,
        step_uuid: str,
        max_bytes: int = 512_000,
    ) -> str:
        """Fetch the ANSI-stripped tail (at most ``max_bytes``) of a pipeline step's log.

        The API answers with a redirect to log storage (S3). Only that first request goes
        through ``_request`` (credentials, retries, API rate limits); storage is streamed by
        ``_download_step_log`` without credentials (PB-058, PB-059, PB-062).
        """
        validated_pipeline_uuid = _validate_path_segment(pipeline_uuid, "pipeline identifier")
        validated_step_uuid = _validate_path_segment(step_uuid, "step identifier")
        path = (
            f"/repositories/{quote(self.workspace, safe='')}/{quote(repo_slug, safe='')}"
            f"/pipelines/{quote(validated_pipeline_uuid, safe='')}"
            f"/steps/{quote(validated_step_uuid, safe='')}/log"
        )
        try:
            # PB-057: the log is served as application/octet-stream, and Bitbucket answers
            # 406 to an Accept of text/plain only.
            response = await self._request(
                "GET", path, headers={"Accept": _STEP_LOG_ACCEPT}, follow_redirects=False
            )
        except BitbucketNotFoundError:
            return ""

        if response.status_code in _REDIRECT_STATUSES:
            location = response.headers.get("Location")
            if not location:
                return ""
            return await self._download_step_log(
                urljoin(str(response.url), location), max_bytes=max_bytes
            )
        if 300 <= response.status_code < 400:
            raise BitbucketAPIError(
                f"Unexpected redirect status {response.status_code} fetching a step log.",
                status_code=response.status_code,
            )
        # Served directly by the API (not seen in practice): already read by ``_request``.
        tail = StreamingLogTailBuffer(max_bytes)
        tail.feed(response.content)
        return tail.finish()

    async def _download_step_log(self, initial_url: str, *, max_bytes: int) -> str:
        """Stream a step log from log storage into a bounded tail buffer.

        Mirrors GitHub's ``_download_blob_log`` (PB-020, PB-021): no Authorization header,
        https only (unless the API itself is http, for a local mock), no credentials in the
        URL, and at most ``_MAX_LOG_REDIRECTS`` further hops. Storage errors, 429 included,
        are reported for this download only and never pause the provider (PB-062). Their
        bodies (S3 XML, signed URLs) are not echoed.
        """
        api_scheme = urlparse(self.base_url).scheme.lower()
        allowed_schemes = {"https"} if api_scheme == "https" else {"https", "http"}
        current_url = initial_url

        for hop in range(_MAX_LOG_REDIRECTS + 1):
            parsed = urlparse(current_url)
            scheme = (parsed.scheme or "").lower()
            if scheme not in allowed_schemes or not parsed.hostname:
                raise BitbucketAPIError(
                    f"Refusing to follow a step log redirect to scheme {scheme or '<empty>'!r}."
                )
            if parsed.username is not None or parsed.password is not None:
                raise BitbucketAPIError(
                    "Refusing to follow a step log redirect URL containing credentials."
                )

            try:
                async with self._log_client.stream("GET", current_url) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("Location")
                        if not location:
                            return ""
                        if hop >= _MAX_LOG_REDIRECTS:
                            break
                        current_url = urljoin(str(response.url), location)
                        continue
                    if response.status_code in {404, 410}:
                        return ""  # expired or removed by retention
                    if response.status_code == 429:
                        raise BitbucketAPIError(
                            "Bitbucket log storage is throttling downloads (HTTP 429). "
                            "Try again in a moment.",
                            status_code=429,
                        )
                    if response.status_code >= 300:
                        raise BitbucketAPIError(
                            f"Bitbucket log storage error (HTTP {response.status_code}).",
                            status_code=response.status_code,
                        )

                    tail = StreamingLogTailBuffer(max_bytes)
                    async for chunk in response.aiter_bytes(chunk_size=_LOG_STREAM_CHUNK_SIZE):
                        tail.feed(chunk)
                    return tail.finish()
            except httpx.HTTPError as exc:
                raise BitbucketAPIError(
                    f"Network error downloading a Bitbucket step log: {type(exc).__name__}"
                ) from exc

        raise BitbucketAPIError("Too many redirects downloading a Bitbucket step log.")
