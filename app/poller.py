"""Smart background poller with multi-provider isolation, active/idle tiers, and backoff."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app.bitbucket_client import BitbucketClient
from app.config import Settings
from app.database import Database, utc_now_iso
from app.models import ACTIVE_STATUSES, PipelineRun, PipelineStatus, ProviderType, Repository
from app.providers.base import (
    CIProvider,
    ProviderAPIError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from app.providers.bitbucket import BitbucketProvider

logger = logging.getLogger(__name__)

_DEFAULT_RATE_LIMIT_BACKOFF_SECONDS = 60.0
_DEFAULT_WEBHOOK_COOLDOWN_SECONDS = 5.0
# How often a trailing webhook refresh re-checks whether an in-flight refresh has finished.
_IN_FLIGHT_RECHECK_SECONDS = 0.25
# Upper bound on remembered unknown webhook repo keys (each is a debounce timestamp).
_MAX_UNKNOWN_WEBHOOK_REPOS = 1000
# Only recently-created PENDING runs keep a repository on the fast active polling cadence.
PENDING_ACTIVE_WINDOW_SECONDS = 3600.0


def _run_needs_fast_poll(run: PipelineRun, now: datetime) -> bool:
    """Return True if a run warrants fast active-interval polling.

    - IN_PROGRESS runs always stay on the fast cadence.
    - PAUSED runs (e.g. awaiting manual deployment approval) fall back to idle polling + webhooks
      so a run waiting for hours/days does not burn 240 requests/hour.
    - PENDING runs stay on the fast cadence only while recently created (<= 1 hour, or if
      created_on is missing), so a run stuck queued on an offline runner backs off.
    """
    if run.status == PipelineStatus.IN_PROGRESS:
        return True
    if run.status == PipelineStatus.PENDING:
        created = _parse_iso(run.created_on)
        if created is None:
            return True
        return (now - created).total_seconds() <= PENDING_ACTIVE_WINDOW_SECONDS
    return False


def _retry_delay(exc: ProviderRateLimitError) -> float:
    """Return the server-provided retry delay, treating an explicit 0 as valid."""
    if exc.retry_after is not None:
        return exc.retry_after
    return _DEFAULT_RATE_LIMIT_BACKOFF_SECONDS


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


class _ProviderRateLimitSkippedError(ProviderRateLimitError):
    """Internal signal that discovery was skipped due to an already-active backoff window."""


class SyncInterruptedError(RuntimeError):
    """A manual sync was refused or cancelled because this poller is stopping.

    Raised when a settings reload (or shutdown) replaces the poller. The replacement poller
    starts its own full sync, so there is nothing for the caller to retry by hand.
    """

    def __init__(self) -> None:
        super().__init__("Sync interrupted: PipeBoard is applying new settings or shutting down.")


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
        webhook_cooldown_seconds: float = _DEFAULT_WEBHOOK_COOLDOWN_SECONDS,
    ) -> None:
        self.settings = settings
        self.db = db
        self.recheck_disabled_seconds = recheck_disabled_seconds
        self.async_refresh_delay = async_refresh_delay
        self.webhook_cooldown_seconds = webhook_cooldown_seconds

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

        self._max_concurrency = max_concurrency
        self._semaphores: dict[ProviderType, asyncio.Semaphore] = {
            ptype: asyncio.Semaphore(max_concurrency) for ptype in self.providers
        }
        self._discovery_locks: dict[ProviderType, asyncio.Lock] = {
            ptype: asyncio.Lock() for ptype in self.providers
        }
        self._fallback_semaphore = asyncio.Semaphore(max_concurrency)
        self._stop_event = asyncio.Event()
        # Set by stop() (cleared by start()): this poller is retired, e.g. replaced by a
        # settings reload. Distinct from _stop_event, which only ends the polling loops.
        self._stopped = False
        self._sync_lock = asyncio.Lock()
        self._in_flight_repos: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._last_discovery: dict[ProviderType, datetime] = {}
        self._last_discovery_attempt: dict[ProviderType, datetime] = {}
        self._first_discovery_failure: dict[ProviderType, datetime] = {}
        self._rate_limit_until: dict[ProviderType, datetime] = {}
        self._rate_limits_restored: bool = False
        self._last_repo_errors: dict[str, str] = {}
        self._provider_errors: dict[ProviderType, str] = {}
        self._provider_discovery_errors: dict[ProviderType, str] = {}
        self._provider_discovery_warnings: dict[ProviderType, str] = {}
        # Webhook debouncing (PB-009) and per-repo refresh coalescing (PB-010).
        self._unknown_webhook_repos: dict[str, datetime] = {}
        self._last_webhook_discovery: dict[ProviderType, datetime] = {}
        self._webhook_last_refresh: dict[str, float] = {}
        self._webhook_pending_probe: dict[str, bool] = {}
        # Strong references: asyncio only keeps weak ones, so an unreferenced task could be
        # garbage-collected mid-flight. stop() cancels everything in this set.
        self._trailing_refresh_tasks: set[asyncio.Task[None]] = set()
        # Manual syncs (POST /api/sync) run as tasks so stop() can cancel them before a
        # settings reload closes this poller's providers (PB-044).
        self._manual_syncs: set[asyncio.Task[dict[str, Any]]] = set()
        # Bounded, TTL'd in-memory cache of runs returned by fetch_recent_pipelines_readonly
        # so clicking a non-first run in the logs drawer keeps its summary strip and run link
        # without writing to SQLite. Values are (run, monotonic fetch time).
        self._readonly_runs: dict[tuple[str, str], tuple[PipelineRun, float]] = {}
        self._max_readonly_runs = 500
        # One in-flight read-only refresh per repo, shared by concurrent stale lookups.
        self._readonly_refreshes: dict[str, asyncio.Task[list[PipelineRun]]] = {}
        # Short-lived memory of read-only fetches that answered 404 (Bitbucket Pipelines
        # disabled, GitHub repo gone or Actions access lost): repo_key -> (message, expiry).
        # Avoids re-calling upstream on every drawer open without writing repo state.
        self._readonly_not_found: dict[str, tuple[str, float]] = {}

    def _get_semaphore(self, provider: ProviderType | None) -> asyncio.Semaphore:
        if provider is None:
            return self._fallback_semaphore
        return self._semaphores.setdefault(
            provider,
            asyncio.Semaphore(self._max_concurrency),
        )

    def _get_discovery_lock(self, provider: ProviderType) -> asyncio.Lock:
        return self._discovery_locks.setdefault(provider, asyncio.Lock())

    async def restore_rate_limits(self) -> None:
        """Restore valid per-provider backoff windows from SQLite and clear expired ones."""
        state = await self.db.get_all_state()
        now = datetime.now(UTC)

        for ptype in self.providers:
            key = f"rate_limit_until:{ptype.value}"
            raw = state.get(key)
            if not raw and ptype == ProviderType.BITBUCKET:
                raw = state.get("rate_limit_until")
            if not raw:
                continue

            until = _parse_iso(raw)
            if until is not None and until > now:
                self._rate_limit_until[ptype] = until
                if not state.get(key):
                    await self._write_state(key, until.isoformat())
            else:
                self._rate_limit_until.pop(ptype, None)
                if state.get(key) is not None:
                    await self._write_state(key, None)

        legacy_raw = state.get("rate_limit_until")
        if legacy_raw:
            legacy_until = _parse_iso(legacy_raw)
            if legacy_until is None or legacy_until <= now:
                await self._write_state("rate_limit_until", None)

        self._rate_limits_restored = True

    async def _ensure_rate_limits_restored(self) -> None:
        if not self._rate_limits_restored:
            await self.restore_rate_limits()

    async def _persist_sync_error(self) -> None:
        """Persist combined per-provider sync errors, or clear when healthy and not rate-limited."""
        if self._provider_errors:
            error_text = "; ".join(
                f"{ptype.value}: {msg}" for ptype, msg in self._provider_errors.items()
            )
            await self._write_state("last_sync_error", error_text)
            return

        now = datetime.now(UTC)
        if not any(self._is_rate_limited(pt, now) for pt in self.providers):
            await self._write_state("last_sync_error", None)

    async def _safe_persist_sync_error(self) -> None:
        """Persist sync errors without letting transient DB failures kill a poll loop."""
        try:
            await self._persist_sync_error()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to persist sync error state: %s", exc)

    async def _write_state(self, key: str, value: str | None) -> None:
        """Write a sync_state key, unless this poller has been stopped.

        After ``stop()`` a settings reload clears the shared sync state for the replacement
        poller, so late writes from this one (e.g. a ``refresh_repo`` background task failing
        on closed providers) must not land. The check runs in the same step as the write's
        lock request (no ``await`` in between); the database write lock is FIFO, so any write
        that passed it is queued ahead of, and overwritten by, the reload's cleanup (PB-044).
        """
        if self._stopped:
            return
        await self.db.set_state(key, value)

    async def _safe_set_state(self, key: str, value: str | None) -> None:
        """Update a sync_state key without letting transient DB failures kill a poll loop."""
        try:
            await self._write_state(key, value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to update sync state '%s': %s", key, exc)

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
        # Never let a shorter window (e.g. an interactive request's brief Retry-After)
        # truncate a longer backoff that is still in force.
        existing = self._rate_limit_until.get(resolved_provider)
        if existing is not None and existing > until:
            until = existing
        self._rate_limit_until[resolved_provider] = until
        await self._safe_set_state(
            f"rate_limit_until:{resolved_provider.value}",
            until.isoformat(),
        )

    async def _clear_rate_limit(self, provider: ProviderType) -> None:
        self._rate_limit_until.pop(provider, None)
        await self._safe_set_state(f"rate_limit_until:{provider.value}", None)

    def _is_rate_limited(self, provider: ProviderType, now: datetime) -> bool:
        until = self._rate_limit_until.get(provider)
        return until is not None and now < until

    def _readonly_run_ttl(self, run: PipelineRun) -> float:
        """Seconds a read-only cached run stays fresh.

        Unfinished runs change status quickly, so they expire on the active poll cadence.
        Finished runs expire on the idle cadence because GitHub re-runs reuse the run ID.
        """
        if run.status in ACTIVE_STATUSES or run.status == PipelineStatus.UNKNOWN:
            return float(self.settings.poll_interval_active)
        return float(self.settings.poll_interval_idle)

    def _cache_readonly_runs(self, repo_key: str, runs: list[PipelineRun]) -> None:
        fetched_at = time.monotonic()
        for run in runs:
            key = (repo_key, run.uuid)
            if key in self._readonly_runs:
                self._readonly_runs.pop(key)
            elif len(self._readonly_runs) >= self._max_readonly_runs:
                self._readonly_runs.pop(next(iter(self._readonly_runs)))
            self._readonly_runs[key] = (run, fetched_at)

    async def get_readonly_run(
        self,
        repo: Repository,
        pipeline_uuid: str,
    ) -> PipelineRun | None:
        """Return a run previously shown by the read-only logs fallback, refreshing it if stale.

        Only runs this worker already fetched via ``fetch_recent_pipelines_readonly`` are
        eligible, so unknown, old or crafted run IDs never trigger an upstream call. Stale
        entries are refreshed with one listing per repo shared by concurrent callers; the old
        entry stays visible to them until that refresh finishes. If the refresh fails or the
        run is no longer among the most recent runs, the entry is dropped and ``None`` is
        returned rather than a run with an outdated status.
        """
        key = (repo.repo_key, pipeline_uuid)
        entry = self._readonly_runs.get(key)
        if entry is None:
            return None
        run, fetched_at = entry
        if time.monotonic() - fetched_at < self._readonly_run_ttl(run):
            return run

        refresh = self._shared_readonly_refresh(repo)
        if refresh is None:
            # Shutting down: don't start new background work or serve a stale status.
            return None
        try:
            await asyncio.shield(refresh)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if refresh.cancelled() and (current is None or current.cancelling() == 0):
                # stop() cancelled the shared refresh; this request itself was not cancelled,
                # so render without a summary instead of failing with CancelledError.
                return None
            raise
        except ProviderAPIError as exc:
            logger.debug("Read-only refresh of run %s failed: %s", pipeline_uuid, exc)
            if self._readonly_runs.get(key) is entry:
                self._readonly_runs.pop(key, None)
            return None
        refreshed = self._readonly_runs.get(key)
        if refreshed is None or refreshed is entry:
            # The run dropped out of the recent listing; never serve its stale status again.
            self._readonly_runs.pop(key, None)
            return None
        return refreshed[0]

    def _shared_readonly_refresh(
        self,
        repo: Repository,
    ) -> asyncio.Task[list[PipelineRun]] | None:
        """Return the in-flight read-only refresh for ``repo``, starting one if needed.

        Returns ``None`` once ``stop()`` has begun, so no refresh task outlives shutdown.
        """
        task = self._readonly_refreshes.get(repo.repo_key)
        if task is not None and not task.done():
            return task
        if self._stop_event.is_set():
            return None
        task = asyncio.create_task(
            self.fetch_recent_pipelines_readonly(repo, limit=5),
            name=f"pipeboard-readonly-refresh:{repo.repo_key}",
        )
        self._readonly_refreshes[repo.repo_key] = task

        def _done(finished: asyncio.Task[list[PipelineRun]], repo_key: str = repo.repo_key) -> None:
            if self._readonly_refreshes.get(repo_key) is finished:
                self._readonly_refreshes.pop(repo_key, None)
            # Mark the result retrieved so an abandoned refresh never logs
            # "Task exception was never retrieved".
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_done)
        return task

    def _remember_readonly_not_found(self, repo_key: str, message: str) -> None:
        if (
            repo_key not in self._readonly_not_found
            and len(self._readonly_not_found) >= self._max_readonly_runs
        ):
            self._readonly_not_found.pop(next(iter(self._readonly_not_found)))
        expires_at = time.monotonic() + float(self.settings.poll_interval_idle)
        self._readonly_not_found[repo_key] = (message, expires_at)

    async def fetch_recent_pipelines_readonly(
        self,
        repo: Repository,
        *,
        limit: int = 5,
    ) -> list[PipelineRun]:
        """Fetch recent runs for UI display without writing pipelines or repo poll state.

        Respects the provider's active rate-limit backoff (raising ``ProviderRateLimitError``
        instead of calling upstream) and its per-provider concurrency semaphore, and records a
        new backoff window when upstream answers with a rate-limit error. A 404 is remembered
        in memory for ``poll_interval_idle`` seconds and re-raised without calling upstream.
        """
        await self._ensure_rate_limits_restored()
        provider = self.providers.get(repo.provider)
        if provider is None:
            return []

        not_found = self._readonly_not_found.get(repo.repo_key)
        if not_found is not None:
            message, expires_at = not_found
            if time.monotonic() < expires_at:
                raise ProviderNotFoundError(message, status_code=404, provider=repo.provider)
            self._readonly_not_found.pop(repo.repo_key, None)

        now = datetime.now(UTC)
        if self._is_rate_limited(repo.provider, now):
            until = self._rate_limit_until.get(repo.provider)
            retry_after = max(1.0, (until - now).total_seconds()) if until else None
            raise ProviderRateLimitError(
                f"{provider.display_name} API rate limit active; try again shortly.",
                retry_after=retry_after,
                provider=repo.provider,
            )

        async with self._get_semaphore(repo.provider):
            now = datetime.now(UTC)
            if self._is_rate_limited(repo.provider, now):
                until = self._rate_limit_until.get(repo.provider)
                retry_after = max(1.0, (until - now).total_seconds()) if until else None
                raise ProviderRateLimitError(
                    f"{provider.display_name} API rate limit active; try again shortly.",
                    retry_after=retry_after,
                    provider=repo.provider,
                )
            try:
                runs = await provider.list_pipelines(repo, limit=limit)
            except ProviderRateLimitError as exc:
                # Start the shared backoff so the poller and later drawer opens stop
                # calling upstream for the reset window, like every other upstream path.
                await self.record_rate_limit(_retry_delay(exc), provider=repo.provider)
                raise
            except ProviderNotFoundError as exc:
                # Remember the 404 for the idle interval so repeated drawer opens don't
                # re-call upstream (the poller's refresh_repo still updates has_pipelines).
                self._remember_readonly_not_found(repo.repo_key, exc.message)
                raise
            self._cache_readonly_runs(repo.repo_key, runs)
            return runs

    def start(self) -> None:
        """Start the background polling loop task."""
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="pipeboard-poller")

    async def stop(self) -> None:
        """Gracefully stop the background polling loop and any pending webhook refreshes.

        Also cancels in-flight manual syncs and retires the poller: later sync-state writes
        are dropped and ``sync_all()`` raises ``SyncInterruptedError``.
        """
        self._stopped = True
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.exception("Background poller task ended with an error: %s", exc)
            finally:
                self._task = None

        # Cancel manual syncs and wait for them, so their `is_syncing` reset lands before
        # stop() returns (and before a reload clears sync state and closes providers).
        manual_syncs = list(self._manual_syncs)
        for task in manual_syncs:
            task.cancel()
        if manual_syncs:
            await asyncio.gather(*manual_syncs, return_exceptions=True)
        self._manual_syncs.clear()

        trailing = list(self._trailing_refresh_tasks)
        for task in trailing:
            task.cancel()
        if trailing:
            await asyncio.gather(*trailing, return_exceptions=True)
        self._trailing_refresh_tasks.clear()
        self._webhook_pending_probe.clear()

        readonly_refreshes = list(self._readonly_refreshes.values())
        for task in readonly_refreshes:
            task.cancel()
        if readonly_refreshes:
            await asyncio.gather(*readonly_refreshes, return_exceptions=True)
        self._readonly_refreshes.clear()

    async def _run_loop(self) -> None:
        """Restore persisted backoff windows and run independent per-provider polling loops."""
        try:
            await self._ensure_rate_limits_restored()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to restore persisted rate-limit windows: %s", exc)

        if not self.providers:
            return
        provider_list = list(self.providers)
        results = await asyncio.gather(
            *(self._run_provider_loop(ptype) for ptype in provider_list),
            return_exceptions=True,
        )
        for ptype, result in zip(provider_list, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                continue
            if isinstance(result, BaseException):
                logger.error(
                    "Provider polling loop exited unexpectedly for %s: %s",
                    ptype.value,
                    result,
                    exc_info=result,
                )

    async def _run_provider_loop(self, ptype: ProviderType) -> None:
        """Run initial sync followed by periodic active/idle polling for a single provider."""
        now = datetime.now(UTC)
        if not self._is_rate_limited(ptype, now):
            if ptype in self._rate_limit_until:
                await self._clear_rate_limit(ptype)
            try:
                _, _, refresh_errors, discovery_warning = await self._sync_provider(ptype)
                combined_warnings = [
                    *([discovery_warning] if discovery_warning else []),
                    *refresh_errors,
                ]
                if combined_warnings:
                    self._provider_errors[ptype] = "; ".join(combined_warnings)
                else:
                    self._provider_errors.pop(ptype, None)
                await self._safe_set_state("last_full_sync", utc_now_iso())
                await self._safe_persist_sync_error()
            except asyncio.CancelledError:
                raise
            except _ProviderRateLimitSkippedError:
                pass
            except ProviderRateLimitError as exc:
                await self.record_rate_limit(_retry_delay(exc), provider=ptype)
                self._provider_errors[ptype] = str(exc)
                await self._safe_persist_sync_error()
                logger.warning("Initial sync rate limited for %s: %s", ptype.value, exc)
            except ProviderAPIError as exc:
                self._provider_errors[ptype] = str(exc)
                await self._safe_persist_sync_error()
                logger.warning("Initial PipeBoard sync failed for %s: %s", ptype.value, exc)
            except Exception as exc:  # pragma: no cover - defensive top-level guard
                logger.exception("Initial PipeBoard sync failed for %s: %s", ptype.value, exc)
                self._provider_errors[ptype] = str(exc)
                await self._safe_persist_sync_error()

        tick_seconds = min(5, self.settings.poll_interval_active)
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=tick_seconds)
                break
            except TimeoutError:
                pass

            try:
                polled = await self._poll_provider_once(ptype, datetime.now(UTC))
                if polled:
                    # Refreshing cached repos while discovery is failing is not a full sync;
                    # keep last_full_sync stale so the dashboard does not hide the outage.
                    if ptype not in self._provider_discovery_errors:
                        await self._safe_set_state("last_full_sync", utc_now_iso())
                    if not any(
                        self._is_rate_limited(pt, datetime.now(UTC)) for pt in self.providers
                    ):
                        await self._safe_set_state("rate_limit_until", None)
                await self._safe_persist_sync_error()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive loop guard
                logger.exception("Background poll tick failed for %s: %s", ptype.value, exc)
                self._provider_errors[ptype] = str(exc)
                await self._safe_persist_sync_error()

    async def discover_repositories(
        self,
        provider: ProviderType | None = None,
    ) -> list[Repository]:
        """Fetch repositories for one or all providers and prune missing entries per provider."""
        await self._ensure_rate_limits_restored()
        if provider is not None:
            prov = self.providers.get(provider)
            if prov is None:
                return []
            async with self._get_discovery_lock(provider):
                now = datetime.now(UTC)
                if self._is_rate_limited(provider, now):
                    until = self._rate_limit_until[provider]
                    remaining = max(1.0, (until - now).total_seconds())
                    raise _ProviderRateLimitSkippedError(
                        f"Discovery skipped: {provider.value} is currently rate-limited.",
                        status_code=429,
                        retry_after=remaining,
                        provider=provider,
                    )
                if provider in self._rate_limit_until:
                    await self._clear_rate_limit(provider)

                try:
                    repos = await prov.list_repositories()
                except ProviderRateLimitError as exc:
                    # Record backoff before releasing the discovery lock so queued callers
                    # rechecking the backoff window immediately skip upstream requests.
                    await self.record_rate_limit(_retry_delay(exc), provider=provider)
                    raise
                except Exception as exc:
                    self._record_discovery_failure(provider, exc)
                    raise

                try:
                    await self.db.upsert_repositories(repos)
                    if getattr(prov, "last_discovery_complete", True):
                        await self.db.prune_missing_repositories(
                            {r.repo_key for r in repos},
                            provider=provider,
                        )
                except Exception as exc:
                    self._record_discovery_failure(provider, exc)
                    raise

                if getattr(prov, "last_discovery_complete", True):
                    self._provider_discovery_warnings.pop(provider, None)
                else:
                    warning = (
                        getattr(prov, "last_discovery_warning", None)
                        or "Repository discovery was incomplete; cached repositories were not "
                        "pruned."
                    )
                    self._provider_discovery_warnings[provider] = warning
                    logger.warning(
                        "Skipping repository pruning for %s: %s",
                        provider.value,
                        warning,
                    )
                completed_at = datetime.now(UTC)
                self._last_discovery[provider] = completed_at
                self._first_discovery_failure.pop(provider, None)
                self._last_discovery_attempt[provider] = completed_at
                self._provider_discovery_errors.pop(provider, None)
                return await self.db.list_repositories(provider=provider)

        for ptype in self.providers:
            await self.discover_repositories(provider=ptype)
        return await self.db.list_repositories()

    def _record_discovery_failure(
        self,
        provider: ProviderType,
        exc: BaseException,
        at: datetime | None = None,
        *,
        is_first: bool = False,
    ) -> None:
        """Remember a failed discovery so the poller throttles retries and surfaces the error."""
        when = at or datetime.now(UTC)
        self._last_discovery_attempt[provider] = when
        if is_first:
            self._first_discovery_failure[provider] = when
        else:
            self._first_discovery_failure.setdefault(provider, when)
        self._provider_discovery_errors[provider] = str(exc)

    def _discovery_retry_interval(self, provider: ProviderType, *, has_cached_repos: bool) -> float:
        """Seconds to wait after the last discovery attempt before trying again.

        With cached repositories the dashboard keeps refreshing them, so discovery runs at the
        idle interval. With none (e.g. the network was not ready at startup) the dashboard
        would sit empty, so a failing discovery is retried quickly and backs off
        exponentially (each wait matches how long the outage has lasted) up to the idle
        interval.
        """
        idle = float(self.settings.poll_interval_idle)
        if has_cached_repos:
            return idle
        first_failure = self._first_discovery_failure.get(provider)
        last_attempt = self._last_discovery_attempt.get(provider)
        if first_failure is None or last_attempt is None:
            return idle
        outage = (last_attempt - first_failure).total_seconds()
        floor = float(min(self.settings.poll_interval_active, self.settings.poll_interval_idle))
        return max(floor, min(idle, outage))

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
        reserved: bool = False,
    ) -> bool:
        """Refresh pipeline history with optional delay and per-provider concurrency limits.

        ``reserved`` means the caller already claimed ``repo_key`` in the in-flight set
        (synchronously, so no other refresh could slip in), so the in-flight check is skipped.
        The slot is still released when the refresh ends.
        """
        await self._ensure_rate_limits_restored()

        if delay_seconds > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay_seconds)
                return False
            except TimeoutError:
                pass

        repo = await self.db.get_repository(repo_key)
        flight_key = repo.repo_key if repo is not None else repo_key

        if not reserved and flight_key in self._in_flight_repos:
            return False

        self._last_repo_errors.pop(repo_key, None)
        self._last_repo_errors.pop(flight_key, None)
        target_provider_hint = (
            repo.provider if repo is not None else _infer_provider_from_key(repo_key)
        )

        self._in_flight_repos.add(flight_key)
        try:
            async with self._get_semaphore(target_provider_hint):
                if repo is None:
                    inferred = _infer_provider_from_key(repo_key)
                    try:
                        if inferred is not None and inferred in self.providers:
                            if self._is_rate_limited(inferred, datetime.now(UTC)):
                                return False
                            await self.discover_repositories(provider=inferred)
                        else:
                            for ptype in self.providers:
                                if self._is_rate_limited(ptype, datetime.now(UTC)):
                                    continue
                                try:
                                    await self.discover_repositories(provider=ptype)
                                except _ProviderRateLimitSkippedError:
                                    continue
                                except ProviderAPIError as exc:
                                    logger.warning(
                                        "Discovery error for %s while locating %s: %s",
                                        ptype.value,
                                        repo_key,
                                        exc,
                                    )
                    except _ProviderRateLimitSkippedError:
                        return False
                    except ProviderRateLimitError as exc:
                        await self.record_rate_limit(
                            _retry_delay(exc),
                            provider=inferred or exc.provider,
                        )
                        self._last_repo_errors[flight_key] = str(exc)
                        await self._safe_set_state("last_sync_error", str(exc))
                        return False
                    except ProviderAPIError as exc:
                        logger.warning("API error locating %s: %s", repo_key, exc)
                        self._last_repo_errors[flight_key] = str(exc)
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

                if not self.settings.is_repo_in_scope(
                    repo.provider, repo.slug, owner=repo.owner, full_name=repo.full_name
                ):
                    logger.warning("Skipping out-of-scope repository %s.", repo.repo_key)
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
                polled_at = datetime.now(UTC)
                is_active = any(_run_needs_fast_poll(run, polled_at) for run in runs)
                await self.db.update_repo_poll_state(
                    repo.repo_key, is_active, polled_at.isoformat()
                )
                return True
        except ProviderRateLimitError as exc:
            target_provider = repo.provider if repo is not None else exc.provider
            await self.record_rate_limit(_retry_delay(exc), provider=target_provider)
            self._last_repo_errors[flight_key] = str(exc)
            await self._safe_set_state("last_sync_error", str(exc))
            logger.warning("Rate limited while refreshing %s: %s", repo_key, exc)
            return False
        except ProviderAPIError as exc:
            logger.warning("Provider API error refreshing %s: %s", repo_key, exc)
            self._last_repo_errors[flight_key] = str(exc)
            return False
        finally:
            self._in_flight_repos.discard(flight_key)

    async def handle_webhook(
        self,
        repo_key: str,
        *,
        force_probe: bool = False,
        pipeline_activity: bool = False,
    ) -> None:
        """Refresh a repository in response to a webhook, debounced and coalesced.

        - Unknown repo: run discovery at most once per ``POLL_INTERVAL_IDLE`` per provider,
          and skip repo keys that discovery recently failed to find (PB-009).
        - Known repo: the first event refreshes immediately. Events within
          ``webhook_cooldown_seconds`` of it, or while a refresh is in flight, fold into a
          single trailing refresh, so the last event (e.g. a run completing) is never
          dropped (PB-010). The trailing refresh probes if any folded event asked to.
        - ``pipeline_activity`` (workflow / commit-status events) shows the repo has
          pipelines, so a repo not yet confirmed as having them is re-probed.
        """
        if self._stop_event.is_set():
            return

        repo = await self.db.get_repository(repo_key)
        if repo is None:
            ptype = _infer_provider_from_key(repo_key)
            if ptype in self.providers and self._get_discovery_lock(ptype).locked():
                # A discovery is already running: wait for its result instead of queueing a
                # second full listing behind it.
                async with self._get_discovery_lock(ptype):
                    pass
                repo = await self.db.get_repository(repo_key)
        if repo is None:
            await self._handle_unknown_repo_webhook(repo_key, force_probe=force_probe)
            return

        if pipeline_activity and repo.has_pipelines is not True:
            force_probe = True

        key = repo.repo_key
        if key in self._webhook_pending_probe:
            self._webhook_pending_probe[key] = self._webhook_pending_probe[key] or force_probe
            return

        now = time.monotonic()
        last = self._webhook_last_refresh.get(key)
        within_cooldown = last is not None and now - last < self.webhook_cooldown_seconds
        if within_cooldown or key in self._in_flight_repos:
            delay = self.webhook_cooldown_seconds - (now - last) if within_cooldown else 0.0
            self._webhook_pending_probe[key] = force_probe
            task = asyncio.create_task(self._run_trailing_webhook_refresh(key, max(delay, 0.0)))
            self._trailing_refresh_tasks.add(task)
            task.add_done_callback(self._trailing_refresh_tasks.discard)
            return

        self._webhook_last_refresh[key] = now
        await self._refresh_claimed(key, force_probe=force_probe)

    async def _refresh_claimed(self, key: str, *, force_probe: bool) -> None:
        """Claim ``key``'s in-flight slot synchronously, then refresh it.

        Callers have just checked the slot is free with no ``await`` since, so the claim is
        atomic: a regular poll cannot take the slot while ``refresh_repo`` looks the repo up,
        which would make this refresh return early and drop the event's ``force_probe``.
        """
        self._in_flight_repos.add(key)
        try:
            await self.refresh_repo(key, force_probe=force_probe, reserved=True)
        finally:
            self._in_flight_repos.discard(key)

    async def _wait_for_stop(self, timeout: float) -> bool:
        """Sleep up to ``timeout`` seconds; return True if the poller was stopped meanwhile."""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def _run_trailing_webhook_refresh(self, key: str, delay: float) -> None:
        try:
            if delay > 0 and await self._wait_for_stop(delay):
                return
            # refresh_repo skips repos already in flight; wait so this event is not dropped.
            while key in self._in_flight_repos:
                if await self._wait_for_stop(_IN_FLIGHT_RECHECK_SECONDS):
                    return
            # Pop before refreshing so events arriving during the refresh schedule a new one.
            force_probe = self._webhook_pending_probe.pop(key, False)
            self._webhook_last_refresh[key] = time.monotonic()
            await self._refresh_claimed(key, force_probe=force_probe)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Trailing webhook refresh failed for %s", key)

    async def _handle_unknown_repo_webhook(self, repo_key: str, *, force_probe: bool) -> None:
        ptype = _infer_provider_from_key(repo_key)
        if ptype is None or ptype not in self.providers:
            return

        now = datetime.now(UTC)
        window = timedelta(seconds=self.settings.poll_interval_idle)
        missed_at = self._unknown_webhook_repos.get(repo_key)
        if missed_at is not None and now - missed_at < window:
            logger.debug("Skipping discovery for recently unknown webhook repo %s", repo_key)
            return

        recent_attempts = [
            ts
            for ts in (
                self._last_discovery_attempt.get(ptype),
                self._last_webhook_discovery.get(ptype),
            )
            if ts is not None
        ]
        if recent_attempts and now - max(recent_attempts) < window:
            # Discovery ran recently and did not find this repo; the next idle discovery will.
            logger.debug("Discovery for %s ran recently; not re-running for %s", ptype, repo_key)
            self._remember_unknown_webhook_repo(repo_key, now)
            return

        self._last_webhook_discovery[ptype] = now
        await self.refresh_repo(repo_key, force_probe=force_probe)
        if await self.db.get_repository(repo_key) is None:
            self._remember_unknown_webhook_repo(repo_key, datetime.now(UTC))

    def _remember_unknown_webhook_repo(self, repo_key: str, when: datetime) -> None:
        repos = self._unknown_webhook_repos
        repos.pop(repo_key, None)
        if len(repos) >= _MAX_UNKNOWN_WEBHOOK_REPOS:
            cutoff = when - timedelta(seconds=self.settings.poll_interval_idle)
            for stale in [k for k, ts in repos.items() if ts < cutoff]:
                del repos[stale]
            while len(repos) >= _MAX_UNKNOWN_WEBHOOK_REPOS:
                repos.pop(next(iter(repos)))
        repos[repo_key] = when

    async def _refresh_targets(
        self,
        target_keys: list[str],
        *,
        force_probe: bool = False,
    ) -> tuple[int, list[str]]:
        """Refresh repositories concurrently while capturing unexpected and API failures."""
        if not target_keys:
            return 0, []

        results = await asyncio.gather(
            *(self.refresh_repo(key, force_probe=force_probe) for key in target_keys),
            return_exceptions=True,
        )
        refreshed = 0
        errors: list[str] = []
        for key, result in zip(target_keys, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                logger.error(
                    "Unexpected error refreshing %s: %s", key, result, exc_info=result
                )
                self._last_repo_errors.pop(key, None)
                errors.append(f"{key}: {result}")
                continue
            if result is True:
                refreshed += 1
            repo_err = self._last_repo_errors.pop(key, None)
            if repo_err:
                errors.append(f"{key}: {repo_err}")
        return refreshed, errors

    async def _sync_provider(
        self,
        provider_type: ProviderType,
        *,
        force_probe: bool = False,
    ) -> tuple[int, int, list[str], str | None]:
        """Discover and refresh eligible repositories for a single provider."""
        repos = await self.discover_repositories(provider=provider_type)
        discovery_warning = self._provider_discovery_warnings.get(provider_type)
        now = datetime.now(UTC)
        targets = [
            repo.repo_key
            for repo in repos
            if self.settings.is_repo_in_scope(
                repo.provider, repo.slug, owner=repo.owner, full_name=repo.full_name
            )
            and (
                force_probe
                or repo.has_pipelines is True
                or self._should_probe_pipelines(repo, now)
            )
        ]
        refreshed, refresh_errors = await self._refresh_targets(
            targets,
            force_probe=force_probe,
        )
        if not self._is_rate_limited(provider_type, datetime.now(UTC)):
            await self._clear_rate_limit(provider_type)
        return len(repos), refreshed, refresh_errors, discovery_warning

    async def sync_all(self, *, force_probe: bool = False) -> dict[str, Any]:
        """Run a full multi-provider discovery and refresh eligible repositories.

        Raises ``SyncInterruptedError`` when this poller is stopping, or when ``stop()``
        cancels the sync mid-way. Cancelling the caller still cancels the sync.
        """
        if self._stopped:
            raise SyncInterruptedError()
        task = asyncio.create_task(
            self._sync_all(force_probe=force_probe), name="pipeboard-manual-sync"
        )
        self._manual_syncs.add(task)
        task.add_done_callback(self._manual_syncs.discard)
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            caller_cancelled = current is not None and current.cancelling() > 0
            if task.cancelled() and not caller_cancelled and self._stopped:
                raise SyncInterruptedError() from None
            raise

    async def _sync_all(self, *, force_probe: bool) -> dict[str, Any]:
        await self._ensure_rate_limits_restored()

        if self._sync_lock.locked():
            return {"discovered": 0, "refreshed": 0}

        async with self._sync_lock:
            try:
                # Inside the try: the write can commit even when its await is cancelled
                # (stop() during the write), and the finally must still reset it.
                await self.db.set_state("is_syncing", "true")
                total_discovered = 0
                total_refreshed = 0
                discovery_errors: list[tuple[ProviderType, ProviderAPIError]] = []
                refresh_error_providers: list[tuple[ProviderType, list[str]]] = []
                incomplete_providers: list[tuple[ProviderType, str]] = []
                skipped_providers: list[ProviderType] = []
                clean_providers = 0

                async def _run_one(
                    ptype: ProviderType,
                ) -> tuple[
                    ProviderType,
                    int,
                    int,
                    ProviderAPIError | None,
                    list[str],
                    str | None,
                    bool,
                ]:
                    now = datetime.now(UTC)
                    if self._is_rate_limited(ptype, now):
                        return ptype, 0, 0, None, [], None, True
                    if ptype in self._rate_limit_until:
                        await self._clear_rate_limit(ptype)
                    try:
                        (
                            discovered,
                            refreshed,
                            refresh_errors,
                            discovery_warning,
                        ) = await self._sync_provider(
                            ptype,
                            force_probe=force_probe,
                        )
                        return (
                            ptype,
                            discovered,
                            refreshed,
                            None,
                            refresh_errors,
                            discovery_warning,
                            False,
                        )
                    except _ProviderRateLimitSkippedError:
                        return ptype, 0, 0, None, [], None, True
                    except ProviderRateLimitError as exc:
                        await self.record_rate_limit(_retry_delay(exc), provider=ptype)
                        return ptype, 0, 0, exc, [], None, False
                    except ProviderAPIError as exc:
                        return ptype, 0, 0, exc, [], None, False

                outcomes = await asyncio.gather(*(_run_one(ptype) for ptype in self.providers))
                for (
                    ptype,
                    discovered,
                    refreshed,
                    err,
                    refresh_errors,
                    discovery_warning,
                    skipped,
                ) in outcomes:
                    if skipped:
                        skipped_providers.append(ptype)
                        continue
                    if err is not None:
                        discovery_errors.append((ptype, err))
                        self._provider_errors[ptype] = str(err)
                        continue

                    total_discovered += discovered
                    total_refreshed += refreshed
                    combined_issues: list[str] = []
                    if discovery_warning:
                        incomplete_providers.append((ptype, discovery_warning))
                        combined_issues.append(discovery_warning)
                    if refresh_errors:
                        refresh_error_providers.append((ptype, refresh_errors))
                        combined_issues.extend(refresh_errors)

                    if combined_issues:
                        self._provider_errors[ptype] = "; ".join(combined_issues)
                    else:
                        clean_providers += 1
                        self._provider_errors.pop(ptype, None)

                attempted = len(self.providers) - len(skipped_providers)
                await self._persist_sync_error()

                if attempted == 0 and skipped_providers:
                    now = datetime.now(UTC)
                    remaining = [
                        max(1.0, (self._rate_limit_until[pt] - now).total_seconds())
                        for pt in skipped_providers
                        if pt in self._rate_limit_until and self._rate_limit_until[pt] > now
                    ]
                    retry_after = min(remaining) if remaining else 60.0
                    skipped_names = ", ".join(pt.value for pt in skipped_providers)
                    raise ProviderRateLimitError(
                        f"Sync skipped: all providers are currently rate-limited "
                        f"({skipped_names}).",
                        status_code=429,
                        retry_after=retry_after,
                        provider=skipped_providers[0] if len(skipped_providers) == 1 else None,
                    )

                if attempted > 0 and len(discovery_errors) == attempted:
                    raise discovery_errors[0][1]

                if (
                    attempted > 0
                    and clean_providers == 0
                    and total_refreshed == 0
                    and (discovery_errors or refresh_error_providers)
                ):
                    if discovery_errors:
                        raise discovery_errors[0][1]
                    first_ptype, first_errs = refresh_error_providers[0]
                    raise ProviderAPIError(
                        "; ".join(first_errs),
                        provider=first_ptype,
                    )

                if attempted > 0:
                    await self._write_state("last_full_sync", utc_now_iso())

                now = datetime.now(UTC)
                any_limited = any(self._is_rate_limited(pt, now) for pt in self.providers)
                if not any_limited:
                    await self._write_state("rate_limit_until", None)

                summary: dict[str, Any] = {
                    "discovered": total_discovered,
                    "refreshed": total_refreshed,
                }
                if skipped_providers:
                    summary["skipped_providers"] = [pt.value for pt in skipped_providers]
                if incomplete_providers:
                    summary["incomplete_providers"] = [pt.value for pt, _ in incomplete_providers]
                    summary["warnings"] = [
                        f"{pt.value}: {msg}" for pt, msg in incomplete_providers
                    ]
                return summary
            finally:
                # Deliberately unguarded: stop() waits for cancelled manual syncs, so this
                # lands before a reload clears state; guarding it would leave "true" behind.
                await self.db.set_state("is_syncing", "false")

    async def _poll_provider_once(self, ptype: ProviderType, now: datetime) -> bool:
        """Execute one smart polling tick for a single provider."""
        if self._is_rate_limited(ptype, now):
            return False
        if ptype in self._rate_limit_until:
            await self._clear_rate_limit(ptype)

        last_disc = self._last_discovery.get(ptype)
        last_attempt = self._last_discovery_attempt.get(ptype)
        if last_disc is not None and (last_attempt is None or last_disc > last_attempt):
            last_attempt = last_disc

        repos = await self.db.list_repositories(provider=ptype)
        retry_interval = self._discovery_retry_interval(ptype, has_cached_repos=bool(repos))
        if last_attempt is None or (now - last_attempt).total_seconds() >= retry_interval:
            had_failure = ptype in self._first_discovery_failure
            try:
                _, _, refresh_errors, discovery_warning = await self._sync_provider(ptype)
                self._provider_discovery_errors.pop(ptype, None)
                combined_issues = [
                    *([discovery_warning] if discovery_warning else []),
                    *refresh_errors,
                ]
                if combined_issues:
                    self._provider_errors[ptype] = "; ".join(combined_issues)
                else:
                    self._provider_errors.pop(ptype, None)
                return True
            except _ProviderRateLimitSkippedError:
                return False
            except ProviderRateLimitError as exc:
                await self.record_rate_limit(_retry_delay(exc), provider=ptype)
                self._provider_errors[ptype] = str(exc)
                logger.warning("Rate limited during discovery for %s: %s", ptype.value, exc)
                return False
            except Exception as exc:
                self._record_discovery_failure(ptype, exc, at=now, is_first=not had_failure)
                self._provider_errors[ptype] = str(exc)
                if isinstance(exc, ProviderAPIError):
                    logger.warning("API error during discovery for %s: %s", ptype.value, exc)
                else:
                    logger.exception("Unexpected error during discovery for %s", ptype.value)
                # Fall through to poll due cached repositories instead of freezing rows.
            repos = await self.db.list_repositories(provider=ptype)

        due_keys: list[str] = []
        for repo in repos:
            if not self.settings.is_repo_in_scope(
                repo.provider, repo.slug, owner=repo.owner, full_name=repo.full_name
            ):
                continue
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

        if not due_keys:
            return False

        _, refresh_errors = await self._refresh_targets(due_keys)
        discovery_error = self._provider_discovery_errors.get(ptype)
        discovery_warning = self._provider_discovery_warnings.get(ptype)
        issues = [
            *([discovery_error] if discovery_error else []),
            *([discovery_warning] if discovery_warning else []),
            *refresh_errors,
        ]
        if issues:
            self._provider_errors[ptype] = "; ".join(issues)
        else:
            self._provider_errors.pop(ptype, None)
        return True

    async def poll_once(self) -> None:
        """Execute one smart polling tick concurrently across all configured providers."""
        await self._ensure_rate_limits_restored()
        now = datetime.now(UTC)
        provider_list = list(self.providers)
        results = await asyncio.gather(
            *(self._poll_provider_once(ptype, now) for ptype in provider_list),
            return_exceptions=True,
        )

        polled_any = False
        synced_any = False
        for ptype, result in zip(provider_list, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                logger.error(
                    "Unexpected error polling %s: %s", ptype.value, result, exc_info=result
                )
                self._provider_errors[ptype] = str(result)
                continue
            if result is True:
                polled_any = True
                if ptype not in self._provider_discovery_errors:
                    synced_any = True

        await self._safe_persist_sync_error()

        if polled_any:
            if synced_any:
                await self._safe_set_state("last_full_sync", utc_now_iso())
            if not any(self._is_rate_limited(pt, datetime.now(UTC)) for pt in self.providers):
                await self._safe_set_state("rate_limit_until", None)
