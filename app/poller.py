"""Smart background poller with multi-provider isolation, active/idle tiers, and backoff."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta

from app.bitbucket_client import BitbucketClient
from app.config import Settings
from app.database import Database, utc_now_iso
from app.models import ProviderType, Repository
from app.providers.base import (
    CIProvider,
    ProviderAPIError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from app.providers.bitbucket import BitbucketProvider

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


def _infer_provider_from_key(repo_key: str) -> ProviderType | None:
    if repo_key.startswith(f"{ProviderType.GITHUB.value}:"):
        return ProviderType.GITHUB
    if repo_key.startswith(f"{ProviderType.BITBUCKET.value}:"):
        return ProviderType.BITBUCKET
    return None


class PipelinePoller:
    """Coordinates multi-provider repository discovery and smart tiered pipeline polling."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        providers: Mapping[ProviderType, CIProvider] | CIProvider | BitbucketClient,
        *,
        max_concurrency: int = 5,
        recheck_disabled_seconds: int = 3600,
        async_refresh_delay: float = 3.0,
    ) -> None:
        self.settings = settings
        self.db = db
        self.recheck_disabled_seconds = recheck_disabled_seconds
        self.async_refresh_delay = async_refresh_delay

        if isinstance(providers, BitbucketClient):
            bb_provider = BitbucketProvider(settings, client=providers)
            self.providers: dict[ProviderType, CIProvider] = {
                ProviderType.BITBUCKET: bb_provider,
            }
            self.client: BitbucketClient | None = providers
        elif isinstance(providers, CIProvider):
            self.providers = {providers.provider_type: providers}
            self.client = providers.client if isinstance(providers, BitbucketProvider) else None
        else:
            self.providers = dict(providers)
            bb = self.providers.get(ProviderType.BITBUCKET)
            self.client = bb.client if isinstance(bb, BitbucketProvider) else None

        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._stop_event = asyncio.Event()
        self._sync_lock = asyncio.Lock()
        self._in_flight_repos: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._last_discovery: dict[ProviderType, datetime] = {}
        self._rate_limit_until: dict[ProviderType, datetime] = {}

    def make_rate_limit_callback(
        self,
        provider: ProviderType,
    ) -> Callable[[float], Awaitable[None]]:
        """Build an async rate-limit callback bound to a specific CI provider."""

        async def _callback(delay_seconds: float) -> None:
            await self.record_rate_limit(delay_seconds, provider=provider)

        return _callback

    async def record_rate_limit(
        self,
        delay_seconds: float,
        provider: ProviderType | None = None,
    ) -> None:
        """Record an active per-provider rate-limit backoff window in memory and SQLite."""
        resolved_provider = provider
        if resolved_provider is None:
            if len(self.providers) == 1:
                resolved_provider = next(iter(self.providers))
            else:
                resolved_provider = ProviderType.BITBUCKET

        until = datetime.now(UTC) + timedelta(seconds=max(delay_seconds, 1.0))
        self._rate_limit_until[resolved_provider] = until
        await self.db.set_state(f"rate_limit_until:{resolved_provider.value}", until.isoformat())

    async def _clear_rate_limit(self, provider: ProviderType) -> None:
        self._rate_limit_until.pop(provider, None)
        await self.db.set_state(f"rate_limit_until:{provider.value}", None)

    def _is_rate_limited(self, provider: ProviderType, now: datetime) -> bool:
        until = self._rate_limit_until.get(provider)
        return until is not None and now < until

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
        """Initial multi-provider sync followed by periodic active/idle polling."""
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

    async def discover_repositories(
        self,
        provider: ProviderType | None = None,
    ) -> list[Repository]:
        """Fetch repositories for one or all providers and prune missing entries per provider."""
        if provider is not None:
            prov = self.providers.get(provider)
            if prov is None:
                return []
            repos = await prov.list_repositories()
            await self.db.upsert_repositories(repos)
            await self.db.prune_missing_repositories(
                {r.repo_key for r in repos},
                provider=provider,
            )
            self._last_discovery[provider] = datetime.now(UTC)
            return await self.db.list_repositories(provider=provider)

        for ptype in self.providers:
            await self.discover_repositories(provider=ptype)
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

    async def refresh_repo(
        self,
        repo_key: str,
        *,
        force_probe: bool = False,
        delay_seconds: float = 0.0,
    ) -> bool:
        """Refresh pipeline history for a repository with optional delay and concurrency limits."""
        if delay_seconds > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay_seconds)
                return False
            except TimeoutError:
                pass

        repo = await self.db.get_repository(repo_key)
        flight_key = repo.repo_key if repo is not None else repo_key

        if flight_key in self._in_flight_repos:
            return False

        self._in_flight_repos.add(flight_key)
        try:
            async with self._semaphore:
                if repo is None:
                    inferred = _infer_provider_from_key(repo_key)
                    try:
                        if inferred is not None and inferred in self.providers:
                            await self.discover_repositories(provider=inferred)
                        else:
                            for ptype in self.providers:
                                if self._is_rate_limited(ptype, datetime.now(UTC)):
                                    continue
                                try:
                                    await self.discover_repositories(provider=ptype)
                                except ProviderAPIError as exc:
                                    logger.warning(
                                        "Discovery error for %s while locating %s: %s",
                                        ptype.value,
                                        repo_key,
                                        exc,
                                    )
                    except ProviderRateLimitError as exc:
                        await self.record_rate_limit(
                            exc.retry_after or 60.0,
                            provider=inferred or exc.provider,
                        )
                        await self.db.set_state("last_sync_error", str(exc))
                        return False
                    except ProviderAPIError as exc:
                        logger.warning("API error locating %s: %s", repo_key, exc)
                        return False

                    repo = await self.db.get_repository(repo_key)
                    if repo is None:
                        logger.debug("Repository %s not found or excluded by regex.", repo_key)
                        return False

                provider = self.providers.get(repo.provider)
                if provider is None:
                    logger.warning(
                        "No provider configured for %s (%s).",
                        repo.repo_key,
                        repo.provider.value,
                    )
                    return False

                now = datetime.now(UTC)
                if self._is_rate_limited(repo.provider, now):
                    return False

                if force_probe or self._should_probe_pipelines(repo, now):
                    has_pipelines = await provider.probe_has_pipelines(repo)
                    if not has_pipelines:
                        await self.db.update_repo_pipeline_status(
                            repo.repo_key,
                            False,
                            now.isoformat(),
                        )
                        await self.db.update_repo_poll_state(
                            repo.repo_key,
                            False,
                            now.isoformat(),
                        )
                        return False
                    await self.db.update_repo_pipeline_status(
                        repo.repo_key,
                        True,
                        now.isoformat(),
                    )
                elif repo.has_pipelines is False:
                    return False

                try:
                    runs = await provider.list_pipelines(repo, limit=10)
                except ProviderNotFoundError:
                    await self.db.update_repo_pipeline_status(
                        repo.repo_key,
                        False,
                        now.isoformat(),
                    )
                    await self.db.update_repo_poll_state(
                        repo.repo_key,
                        False,
                        now.isoformat(),
                    )
                    return False

                await self.db.upsert_pipelines(runs)
                is_active = any(run.is_active for run in runs[:3])
                await self.db.update_repo_poll_state(repo.repo_key, is_active, utc_now_iso())
                return True
        except ProviderRateLimitError as exc:
            target_provider = repo.provider if repo is not None else exc.provider
            await self.record_rate_limit(exc.retry_after or 60.0, provider=target_provider)
            await self.db.set_state("last_sync_error", str(exc))
            logger.warning("Rate limited while refreshing %s: %s", repo_key, exc)
            return False
        except ProviderAPIError as exc:
            logger.warning("Provider API error refreshing %s: %s", repo_key, exc)
            return False
        finally:
            self._in_flight_repos.discard(flight_key)

    async def _sync_provider(
        self,
        provider_type: ProviderType,
        *,
        force_probe: bool = False,
    ) -> tuple[int, int]:
        """Discover and refresh eligible repositories for a single provider."""
        repos = await self.discover_repositories(provider=provider_type)
        now = datetime.now(UTC)
        targets = [
            repo
            for repo in repos
            if force_probe
            or repo.has_pipelines is True
            or self._should_probe_pipelines(repo, now)
        ]
        results = await asyncio.gather(
            *(self.refresh_repo(repo.repo_key, force_probe=force_probe) for repo in targets),
            return_exceptions=True,
        )
        refreshed = sum(1 for r in results if r is True)
        if not self._is_rate_limited(provider_type, datetime.now(UTC)):
            await self._clear_rate_limit(provider_type)
        return len(repos), refreshed

    async def sync_all(self, *, force_probe: bool = False) -> dict[str, int]:
        """Run a full multi-provider discovery and refresh eligible repositories."""
        if self._sync_lock.locked():
            return {"discovered": 0, "refreshed": 0}

        async with self._sync_lock:
            await self.db.set_state("is_syncing", "true")
            try:
                total_discovered = 0
                total_refreshed = 0
                errors: list[tuple[ProviderType, ProviderAPIError]] = []

                async def _run_one(
                    ptype: ProviderType,
                ) -> tuple[ProviderType, int, int, ProviderAPIError | None]:
                    try:
                        discovered, refreshed = await self._sync_provider(
                            ptype,
                            force_probe=force_probe,
                        )
                        return ptype, discovered, refreshed, None
                    except ProviderRateLimitError as exc:
                        await self.record_rate_limit(exc.retry_after or 60.0, provider=ptype)
                        return ptype, 0, 0, exc
                    except ProviderAPIError as exc:
                        return ptype, 0, 0, exc

                outcomes = await asyncio.gather(*(_run_one(ptype) for ptype in self.providers))
                for ptype, discovered, refreshed, err in outcomes:
                    if err is not None:
                        errors.append((ptype, err))
                    else:
                        total_discovered += discovered
                        total_refreshed += refreshed

                if errors and len(errors) == len(self.providers):
                    error_text = (
                        str(errors[0][1])
                        if len(errors) == 1
                        else "; ".join(f"{pt.value}: {exc}" for pt, exc in errors)
                    )
                    await self.db.set_state("last_sync_error", error_text)
                    raise errors[0][1]

                await self.db.set_state("last_full_sync", utc_now_iso())
                now = datetime.now(UTC)
                any_limited = any(self._is_rate_limited(pt, now) for pt in self.providers)
                if not any_limited:
                    await self.db.set_state("rate_limit_until", None)

                if errors:
                    await self.db.set_state(
                        "last_sync_error",
                        "; ".join(f"{pt.value}: {exc}" for pt, exc in errors),
                    )
                elif not any_limited:
                    await self.db.set_state("last_sync_error", None)

                return {"discovered": total_discovered, "refreshed": total_refreshed}
            finally:
                await self.db.set_state("is_syncing", "false")

    async def poll_once(self) -> None:
        """Execute one smart polling tick per provider respecting intervals and rate limits."""
        now = datetime.now(UTC)
        polled_any = False
        due_keys: list[str] = []

        for ptype in self.providers:
            if self._is_rate_limited(ptype, now):
                continue
            if ptype in self._rate_limit_until:
                await self._clear_rate_limit(ptype)

            last_disc = self._last_discovery.get(ptype)
            if (
                last_disc is None
                or (now - last_disc).total_seconds() >= self.settings.poll_interval_idle
            ):
                try:
                    await self._sync_provider(ptype)
                    polled_any = True
                except ProviderRateLimitError as exc:
                    await self.record_rate_limit(exc.retry_after or 60.0, provider=ptype)
                    await self.db.set_state("last_sync_error", str(exc))
                    logger.warning("Rate limited during discovery for %s: %s", ptype.value, exc)
                except ProviderAPIError as exc:
                    await self.db.set_state("last_sync_error", str(exc))
                    logger.warning("API error during discovery for %s: %s", ptype.value, exc)
                continue

            repos = await self.db.list_repositories(provider=ptype)
            for repo in repos:
                if repo.has_pipelines is None or self._should_probe_pipelines(repo, now):
                    due_keys.append(repo.repo_key)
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
                    due_keys.append(repo.repo_key)

        if due_keys:
            await asyncio.gather(
                *(self.refresh_repo(key) for key in due_keys),
                return_exceptions=True,
            )
            polled_any = True

        if polled_any:
            await self.db.set_state("last_full_sync", utc_now_iso())
            if not any(self._is_rate_limited(pt, datetime.now(UTC)) for pt in self.providers):
                await self.db.set_state("rate_limit_until", None)
