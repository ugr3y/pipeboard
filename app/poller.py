"""Smart background poller with active/idle tiers and rate-limit protection."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

from app.bitbucket_client import (
    BitbucketAPIError,
    BitbucketClient,
    BitbucketNotFoundError,
    BitbucketRateLimitError,
)
from app.config import Settings
from app.database import Database, utc_now_iso
from app.models import Repository

logger = logging.getLogger(__name__)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


class PipelinePoller:
    """Coordinates repository discovery and smart tiered pipeline polling."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        client: BitbucketClient,
        *,
        max_concurrency: int = 5,
        recheck_disabled_seconds: int = 3600,
    ) -> None:
        self.settings = settings
        self.db = db
        self.client = client
        self.recheck_disabled_seconds = recheck_disabled_seconds

        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._stop_event = asyncio.Event()
        self._sync_lock = asyncio.Lock()
        self._in_flight_repos: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._last_discovery: datetime | None = None
        self._rate_limit_until: datetime | None = None

    async def record_rate_limit(self, delay_seconds: float) -> None:
        """Record an active rate-limit backoff window in memory and SQLite."""
        until = datetime.now(UTC) + timedelta(seconds=max(delay_seconds, 1.0))
        self._rate_limit_until = until
        await self.db.set_state("rate_limit_until", until.isoformat())

    def _is_rate_limited(self, now: datetime) -> bool:
        return self._rate_limit_until is not None and now < self._rate_limit_until

    def start(self) -> None:
        """Start the background polling loop task."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="pipeboard-poller")

    async def stop(self) -> None:
        """Gracefully stop the background polling loop task."""
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_loop(self) -> None:
        """Initial workspace sync followed by periodic active/idle polling."""
        try:
            await self.sync_all()
        except Exception as exc:  # pragma: no cover - defensive top-level guard
            logger.exception("Initial PipeBoard sync failed: %s", exc)
            await self.db.set_state("last_sync_error", str(exc))

        tick_seconds = min(5, self.settings.poll_interval_active)
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=tick_seconds)
                break
            except TimeoutError:
                pass

            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive loop guard
                logger.exception("Background poll tick failed: %s", exc)
                await self.db.set_state("last_sync_error", str(exc))

    async def discover_repositories(self) -> list[Repository]:
        """Fetch workspace repositories from Bitbucket and synchronize the local cache."""
        repos = await self.client.list_repositories()
        await self.db.upsert_repositories(repos)
        await self.db.prune_missing_repositories({r.slug for r in repos})
        self._last_discovery = datetime.now(UTC)
        return await self.db.list_repositories()

    def _should_probe_pipelines(self, repo: Repository, now: datetime) -> bool:
        if repo.has_pipelines is None:
            return True
        if repo.has_pipelines is False:
            checked = _parse_iso(repo.pipelines_checked_at)
            if checked is None:
                return True
            return (now - checked).total_seconds() >= self.recheck_disabled_seconds
        return False

    async def refresh_repo(self, repo_slug: str, *, force_probe: bool = False) -> bool:
        """Refresh pipeline history for a single repository with concurrency limits."""
        if repo_slug in self._in_flight_repos:
            return False

        self._in_flight_repos.add(repo_slug)
        try:
            async with self._semaphore:
                repo = await self.db.get_repository(repo_slug)
                if repo is None:
                    await self.discover_repositories()
                    repo = await self.db.get_repository(repo_slug)
                    if repo is None:
                        logger.debug("Repository %s not found or excluded by regex.", repo_slug)
                        return False

                now = datetime.now(UTC)
                if force_probe or self._should_probe_pipelines(repo, now):
                    yaml_content = await self.client.get_pipelines_yaml(
                        repo.slug,
                        ref=repo.mainbranch or "HEAD",
                    )
                    if yaml_content is None:
                        await self.db.update_repo_pipeline_status(repo.slug, False, now.isoformat())
                        await self.db.update_repo_poll_state(repo.slug, False, now.isoformat())
                        return False
                    await self.db.update_repo_pipeline_status(repo.slug, True, now.isoformat())
                elif repo.has_pipelines is False:
                    return False

                try:
                    runs = await self.client.list_pipelines(repo.slug, pagelen=10)
                except BitbucketNotFoundError:
                    await self.db.update_repo_pipeline_status(repo.slug, False, now.isoformat())
                    await self.db.update_repo_poll_state(repo.slug, False, now.isoformat())
                    return False

                await self.db.upsert_pipelines(runs)
                is_active = any(run.is_active for run in runs[:3])
                await self.db.update_repo_poll_state(repo.slug, is_active, utc_now_iso())
                return True
        except BitbucketRateLimitError as exc:
            await self.record_rate_limit(exc.retry_after or 60.0)
            await self.db.set_state("last_sync_error", str(exc))
            logger.warning("Rate limited while refreshing %s: %s", repo_slug, exc)
            return False
        except BitbucketAPIError as exc:
            logger.warning("Bitbucket API error refreshing %s: %s", repo_slug, exc)
            return False
        finally:
            self._in_flight_repos.discard(repo_slug)

    async def sync_all(self, *, force_probe: bool = False) -> dict[str, int]:
        """Run a full workspace discovery and refresh eligible repositories."""
        if self._sync_lock.locked():
            return {"discovered": 0, "refreshed": 0}

        async with self._sync_lock:
            await self.db.set_state("is_syncing", "true")
            try:
                repos = await self.discover_repositories()
                now = datetime.now(UTC)
                targets = [
                    repo
                    for repo in repos
                    if force_probe
                    or repo.has_pipelines is True
                    or self._should_probe_pipelines(repo, now)
                ]
                results = await asyncio.gather(
                    *(self.refresh_repo(repo.slug, force_probe=force_probe) for repo in targets),
                    return_exceptions=True,
                )
                refreshed = sum(1 for r in results if r is True)
                await self.db.set_state("last_full_sync", utc_now_iso())
                if not self._is_rate_limited(datetime.now(UTC)):
                    await self.db.set_state("rate_limit_until", None)
                await self.db.set_state("last_sync_error", None)
                return {"discovered": len(repos), "refreshed": refreshed}
            except BitbucketRateLimitError as exc:
                await self.record_rate_limit(exc.retry_after or 60.0)
                await self.db.set_state("last_sync_error", str(exc))
                raise
            except BitbucketAPIError as exc:
                await self.db.set_state("last_sync_error", str(exc))
                raise
            finally:
                await self.db.set_state("is_syncing", "false")

    async def poll_once(self) -> None:
        """Execute one smart polling tick respecting active/idle intervals and rate limits."""
        now = datetime.now(UTC)
        if self._is_rate_limited(now):
            return

        if (
            self._last_discovery is None
            or (now - self._last_discovery).total_seconds() >= self.settings.poll_interval_idle
        ):
            await self.sync_all()
            return

        repos = await self.db.list_repositories()
        due_slugs: list[str] = []

        for repo in repos:
            if repo.has_pipelines is None or self._should_probe_pipelines(repo, now):
                due_slugs.append(repo.slug)
                continue
            if repo.has_pipelines is False:
                continue

            last_polled = _parse_iso(repo.last_polled_at)
            interval = (
                self.settings.poll_interval_active
                if repo.is_active_run
                else self.settings.poll_interval_idle
            )
            if last_polled is None or (now - last_polled).total_seconds() >= interval:
                due_slugs.append(repo.slug)

        if due_slugs:
            await asyncio.gather(
                *(self.refresh_repo(slug) for slug in due_slugs),
                return_exceptions=True,
            )
            await self.db.set_state("last_full_sync", utc_now_iso())
