"""Bitbucket Cloud CIProvider implementation wrapping BitbucketClient."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx

from app.bitbucket_client import (
    MAX_INLINE_RETRY_SLEEP_SECONDS,
    BitbucketAPIError,
    BitbucketClient,
)
from app.config import Settings
from app.models import (
    ParsedPipelinesYaml,
    PipelineRun,
    PipelineStep,
    ProviderCapabilities,
    ProviderType,
    Repository,
    TriggerPipelineRequest,
)
from app.providers.base import ProviderRateLimitError
from app.yaml_parser import parse_bitbucket_pipelines_yaml


class BitbucketProvider:
    """CIProvider adapter for Bitbucket Cloud Pipelines."""

    provider_type: ProviderType = ProviderType.BITBUCKET
    display_name: str = "Bitbucket Cloud"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_live_logs=True,
        supports_secured_vars=True,
        supports_adhoc_vars=True,
        supports_native_rerun=False,
        supports_default_pipeline=True,
    )

    def __init__(
        self,
        settings: Settings,
        *,
        client: BitbucketClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 3,
        base_backoff: float = 1.0,
        max_inline_retry_sleep: float = MAX_INLINE_RETRY_SLEEP_SECONDS,
        on_rate_limit: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.client = client or BitbucketClient(
            settings,
            transport=transport,
            max_retries=max_retries,
            base_backoff=base_backoff,
            max_inline_retry_sleep=max_inline_retry_sleep,
            on_rate_limit=on_rate_limit,
        )

    @property
    def on_rate_limit(self) -> Callable[[float], Awaitable[None]] | None:
        return self.client.on_rate_limit

    @on_rate_limit.setter
    def on_rate_limit(self, callback: Callable[[float], Awaitable[None]] | None) -> None:
        self.client.on_rate_limit = callback

    @property
    def last_discovery_complete(self) -> bool:
        return self.client.last_discovery_complete

    @property
    def last_discovery_warning(self) -> str | None:
        return self.client.last_discovery_warning

    async def aclose(self) -> None:
        """Close the underlying BitbucketClient."""
        await self.client.aclose()

    async def __aenter__(self) -> BitbucketProvider:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def list_repositories(self) -> list[Repository]:
        """List workspace repositories from Bitbucket Cloud."""
        return await self.client.list_repositories()

    async def probe_has_pipelines(self, repo: Repository) -> bool:
        """Check whether bitbucket-pipelines.yml exists on the repository's main branch."""
        yaml_content = await self.client.get_pipelines_yaml(
            repo.slug,
            ref=repo.mainbranch or "HEAD",
        )
        return yaml_content is not None

    async def list_pipelines(self, repo: Repository, limit: int = 10) -> list[PipelineRun]:
        """Fetch recent Bitbucket pipeline runs for a repository."""
        runs = await self.client.list_pipelines(repo.slug, pagelen=limit)
        for run in runs:
            run.provider = ProviderType.BITBUCKET
            run.repo_key = repo.repo_key
            if not run.run_url and repo.web_url:
                base = repo.web_url.rstrip("/")
                run.run_url = f"{base}/pipelines/results/{run.build_number}"
        return runs

    async def list_branches(self, repo: Repository) -> list[str]:
        """List branch names for a Bitbucket repository."""
        return await self.client.list_branches(repo.slug)

    async def get_trigger_metadata(
        self,
        repo: Repository,
        branch: str,
    ) -> tuple[ParsedPipelinesYaml, str | None]:
        """Fetch and parse bitbucket-pipelines.yml for the selected branch."""
        try:
            raw_yaml = await self.client.get_pipelines_yaml(repo.slug, ref=branch)
        except ProviderRateLimitError:
            raise
        except BitbucketAPIError as exc:
            return ParsedPipelinesYaml(), exc.message

        if raw_yaml is None:
            return ParsedPipelinesYaml(), f"No bitbucket-pipelines.yml found on branch '{branch}'."

        parsed = await asyncio.to_thread(parse_bitbucket_pipelines_yaml, raw_yaml)
        return parsed, parsed.parse_error

    async def trigger_pipeline(
        self,
        repo: Repository,
        request: TriggerPipelineRequest,
    ) -> PipelineRun | None:
        """Trigger a default/branch or custom pipeline on Bitbucket Cloud."""
        run = await self.client.trigger_pipeline(
            repo_slug=repo.slug,
            branch=request.branch,
            custom_pipeline=request.custom_pipeline,
            variables=request.variables,
        )
        run.provider = ProviderType.BITBUCKET
        run.repo_key = repo.repo_key
        if not run.run_url and repo.web_url:
            base = repo.web_url.rstrip("/")
            run.run_url = f"{base}/pipelines/results/{run.build_number}"
        return run

    async def rerun_pipeline(
        self,
        repo: Repository,
        target_run: PipelineRun | None,
    ) -> PipelineRun | None:
        """Re-trigger a previous pipeline execution on Bitbucket Cloud."""
        if target_run is None:
            branch = repo.mainbranch or "main"
            custom_pipeline = None
        else:
            branch = target_run.ref_name or repo.mainbranch or "main"
            custom_pipeline = target_run.selector_pattern if target_run.is_custom else None

        run = await self.client.trigger_pipeline(
            repo_slug=repo.slug,
            branch=branch,
            custom_pipeline=custom_pipeline,
        )
        run.provider = ProviderType.BITBUCKET
        run.repo_key = repo.repo_key
        if not run.run_url and repo.web_url:
            base = repo.web_url.rstrip("/")
            run.run_url = f"{base}/pipelines/results/{run.build_number}"
        return run

    async def list_steps(self, repo: Repository, pipeline_uuid: str) -> list[PipelineStep]:
        """Fetch steps for a specific Bitbucket pipeline run."""
        return await self.client.list_pipeline_steps(repo.slug, pipeline_uuid)

    async def get_step_log(
        self,
        repo: Repository,
        pipeline_uuid: str,
        step_uuid: str,
        max_bytes: int = 512_000,
    ) -> str:
        """Fetch ANSI-stripped terminal log output for a Bitbucket pipeline step."""
        return await self.client.get_step_log(
            repo.slug,
            pipeline_uuid,
            step_uuid,
            max_bytes=max_bytes,
        )
