"""Hot-reloadable runtime: owns the database, CI providers and poller for one app instance.

PipeBoard boots into **Setup Mode** when no CI provider is configured (no providers, no
poller) and switches live to **Running Mode** once ``apply_ui_config`` saves a valid
configuration, without restarting the process. Later ``/settings`` edits go through the
same path and swap providers and poller in place.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.datastructures import State
from starlette.types import ASGIApp, Receive, Scope, Send

from app.bitbucket_client import BitbucketClient
from app.config import Settings, validate_merged_settings
from app.config_store import (
    INFRA_ONLY_FIELDS,
    SECRET_CONFIG_FIELDS,
    UI_CONFIG_FIELDS,
    ConfigStore,
    EnvConfigSnapshot,
    merge_config_values,
)
from app.database import Database
from app.models import ProviderType
from app.poller import PipelinePoller
from app.providers.base import CIProvider
from app.providers.bitbucket import BitbucketProvider
from app.providers.connection_test import (
    ConnectionTestResult,
    test_bitbucket_connection,
    test_github_connection,
)
from app.providers.github import GitHubProvider
from app.security import SetupTokenThrottle, clear_password_cache, hash_dashboard_password

logger = logging.getLogger(__name__)

# A changed value in any of these means the provider talks to a different account (or the
# same one differently), so its persisted rate-limit backoff no longer applies.
_PROVIDER_IDENTITY_FIELDS: dict[ProviderType, tuple[str, ...]] = {
    ProviderType.BITBUCKET: (
        "bitbucket_workspace",
        "bitbucket_email",
        "bitbucket_token",
        "bitbucket_auth_type",
        "bitbucket_api_base",
    ),
    ProviderType.GITHUB: (
        "github_token",
        "github_owner",
        "github_owner_type",
        "github_api_base",
    ),
}
# Written by older releases for Bitbucket only; still read by the poller and dashboard.
_LEGACY_RATE_LIMIT_KEY = "rate_limit_until"

# (token field, API base field, token label, API base label) per provider. A saved token is
# only ever sent to the API base it was saved with.
_PROVIDER_CREDENTIALS: dict[ProviderType, tuple[str, str, str, str]] = {
    ProviderType.BITBUCKET: (
        "bitbucket_token",
        "bitbucket_api_base",
        "Bitbucket token",
        "Bitbucket API base URL",
    ),
    ProviderType.GITHUB: (
        "github_token",
        "github_api_base",
        "GitHub token",
        "GitHub API base URL",
    ),
}

_SETUP_TOKEN_BYTES = 24

# A reload retires the old providers instead of closing them at once: requests that started
# before it may still be using them (PB-052). They are closed when the last such request
# finishes, or once this grace period has passed, so a stuck request cannot keep them open.
RETIRED_PROVIDER_GRACE_SECONDS = 300.0


@dataclass
class _RetiredProviders:
    """Providers unpublished by a reload, waiting for the requests that may hold them."""

    generation: int  # requests that started in this generation or earlier may hold them
    providers: dict[ProviderType, CIProvider]
    retired_at: float


def resolve_log_level(name: str) -> int:
    """Map a LOG_LEVEL name to a logging level, falling back to INFO for unknown names.

    ``getattr(logging, name.upper())`` is unsafe: it also resolves non-level attributes
    such as ``BASIC_FORMAT``, which ``setLevel`` rejects with ``ValueError``.
    """
    level = logging.getLevelNamesMapping().get(name.strip().upper())
    if level is None:
        logger.warning("Unknown LOG_LEVEL %r; using INFO.", name)
        return logging.INFO
    return level


class SetupAlreadyCompletedError(RuntimeError):
    """Initial setup already finished; a second ``/setup`` submission must not overwrite it."""

    status_code = 409

    def __init__(self) -> None:
        super().__init__("PipeBoard is already configured; use /settings to change it.")


class TokenDestinationError(ValueError):
    """A saved provider token would be sent to a different API base URL.

    Otherwise anyone who can change settings could point the API base at their own server
    and have PipeBoard deliver the saved token there. Changing the API base therefore
    requires entering the token in the same submission.
    """

    status_code = 422


def _normalized_api_base(value: Any, field: str) -> str:
    text = str(value or "").strip().rstrip("/")
    return text or str(Settings.model_fields[field].default)


def snapshot_from_settings(settings: Settings) -> EnvConfigSnapshot:
    """Treat an explicitly constructed ``Settings`` as the environment layer.

    ``create_app(settings=...)`` stands in for a ``Settings()`` read from the environment,
    so every non-default value it carries is reported as environment-managed (locked).
    """
    values: dict[str, str] = {}
    for name, info in Settings.model_fields.items():
        value = getattr(settings, name)
        if value == info.default or value is None:
            continue
        text = str(value).lower() if isinstance(value, bool) else str(value)
        if text.strip():
            values[name] = text
    return EnvConfigSnapshot(values=values)


class PipeBoardRuntime:
    """Lifecycle and live-reload controller behind ``app.state``.

    Request handlers keep reading ``app.state.settings``, ``app.state.providers``,
    ``app.state.poller`` etc.; this class is the only writer and swaps them atomically
    (from the event loop's point of view) on every reload.
    """

    def __init__(
        self,
        state: State,
        settings: Settings,
        *,
        env_snapshot: EnvConfigSnapshot,
        config_store: ConfigStore,
        stored_config: Mapping[str, Any] | None = None,
        start_poller: bool = True,
        bitbucket_transport: httpx.AsyncBaseTransport | None = None,
        github_transport: httpx.AsyncBaseTransport | None = None,
        github_blob_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._state = state
        self.settings = settings
        self.env_snapshot = env_snapshot
        self.config_store = config_store
        # What config.json holds (the UI layer below env): the base for the next save.
        self._stored: dict[str, Any] = dict(stored_config or {})
        self.start_poller = start_poller
        self._bitbucket_transport = bitbucket_transport
        self._github_transport = github_transport
        self._github_blob_transport = github_blob_transport

        self.db: Database | None = None
        self.providers: dict[ProviderType, CIProvider] = {}
        self.bitbucket_client: BitbucketClient | None = None
        self.poller: PipelinePoller | None = None
        self.setup_token: str | None = None
        self.setup_throttle = SetupTokenThrottle()
        self._reload_lock = asyncio.Lock()
        self._stopped = False
        # In-flight requests per provider generation (bumped by every reload), so a reload
        # never closes providers that a running request still uses (PB-052).
        self._generation = 0
        self._requests_by_generation: dict[int, int] = {}
        self._retired: list[_RetiredProviders] = []
        self._closing: set[asyncio.Task[None]] = set()

        state.runtime = self
        state.settings = settings

    # ------------------------------------------------------------------
    # Introspection used by the setup/settings routes
    # ------------------------------------------------------------------

    @property
    def is_configured(self) -> bool:
        return self.settings.is_configured

    @property
    def env_locked_fields(self) -> frozenset[str]:
        """Fields managed by the environment, shown read-only in the UI."""
        return self.env_snapshot.locked_fields

    @property
    def requires_setup_token(self) -> bool:
        """Whether ``/setup`` submissions must carry the bootstrap token."""
        return self.setup_token is not None

    @property
    def stored_config(self) -> dict[str, Any]:
        """A copy of the UI-managed values (what config.json holds)."""
        return dict(self._stored)

    async def preview_ui_config(
        self,
        updates: Mapping[str, Any],
        *,
        clear: Collection[str] = (),
        use_saved: bool = True,
    ) -> dict[str, Any]:
        """Return the merged values ``apply_ui_config`` would validate, without saving.

        Used by "Test Connection" so a blank secret input tests the saved secret.
        ``use_saved=False`` merges only the environment and ``updates`` (Setup Mode must
        never reach values someone else just saved). The dashboard password is ignored
        here (hashing it is slow and nothing needs it).
        """
        updates = {k: v for k, v in updates.items() if k != "dashboard_password"}
        stored, _ = await self._next_stored_config(updates, clear, base=None if use_saved else {})
        return merge_config_values(self.env_snapshot, stored)

    def check_token_destinations(
        self,
        updates: Mapping[str, Any],
        merged: Mapping[str, Any],
        providers: Collection[ProviderType] = tuple(_PROVIDER_CREDENTIALS),
    ) -> None:
        """Raise ``TokenDestinationError`` if a token not typed in ``updates`` would be
        sent to an API base other than the live one (see ``TokenDestinationError``).

        ``merged`` is the candidate configuration (env over config.json). Called under the
        reload lock by ``apply_ui_config``, so a concurrent save cannot slip in between.
        """
        locked = self.env_snapshot.locked_fields
        for provider in providers:
            token_field, base_field, token_label, base_label = _PROVIDER_CREDENTIALS[provider]
            if not str(merged.get(token_field) or "").strip():
                continue  # no token would be sent
            current = _normalized_api_base(getattr(self.settings, base_field), base_field)
            if _normalized_api_base(merged.get(base_field), base_field) == current:
                continue
            if token_field in locked:
                raise TokenDestinationError(
                    f"{token_field.upper()} is set in the environment, so "
                    f"{base_field.upper()} must be changed there too."
                )
            if not str(updates.get(token_field) or "").strip():
                raise TokenDestinationError(
                    f"Re-enter the {token_label} to use it with a different {base_label}: "
                    "a saved token is only sent to the API it was saved for."
                )

    async def test_connection(
        self, provider: ProviderType, settings: Settings
    ) -> ConnectionTestResult:
        """Run the read-only connection probe for ``provider`` (with any test transport)."""
        if provider == ProviderType.BITBUCKET:
            return await test_bitbucket_connection(settings, transport=self._bitbucket_transport)
        return await test_github_connection(settings, transport=self._github_transport)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Connect the database, then start Running Mode or enter Setup Mode."""
        db = Database(self.settings.database_path)
        await db.connect()
        self.db = db
        self._state.db = db

        if self.settings.is_configured:
            providers, bitbucket_client, poller = self._build_providers(self.settings)
            self._publish(self.settings, providers, bitbucket_client, poller)
            logger.info(
                "PipeBoard started with providers: %s.",
                ", ".join(p.value for p in self.settings.enabled_providers),
            )
            if self.start_poller:
                poller.start()
            return

        self._publish(self.settings, {}, None, None)
        if not self.settings.is_loopback_only or self.settings.setup_token:
            self.setup_token = self.settings.setup_token or secrets.token_urlsafe(
                _SETUP_TOKEN_BYTES
            )
        self._log_setup_banner()

    async def shutdown(self) -> None:
        """Stop the poller, close providers and the database; never raises."""
        async with self._reload_lock:
            self._stopped = True
            poller, providers, db = self.poller, self.providers, self.db
            if poller is not None:
                try:
                    await poller.stop()
                except Exception:
                    logger.exception("Error stopping background poller during shutdown")
            await self._close_providers(providers, during="shutdown")
            # Providers retired by a reload, even if requests still hold them.
            self._close_retired_providers(force=True)
            if self._closing:
                await asyncio.gather(*self._closing, return_exceptions=True)
            if db is not None:
                try:
                    await db.close()
                except Exception:
                    logger.exception("Error closing database during shutdown")

    # ------------------------------------------------------------------
    # Live reload
    # ------------------------------------------------------------------

    async def apply_ui_config(
        self,
        updates: Mapping[str, Any],
        *,
        from_setup: bool,
        clear: Collection[str] = (),
    ) -> Settings:
        """Validate, persist and live-apply a configuration submitted from the UI.

        ``updates`` maps setting names to submitted values:

        - absent or ``None``: keep the saved value;
        - blank string: a non-secret field falls back to its default, while a secret
          (token, webhook secret, password) keeps its saved value;
        - anything else replaces the saved value. ``dashboard_password`` is stored only
          as its scrypt hash.

        ``clear`` names fields to remove from config.json (e.g. a "Clear" checkbox next to
        a saved secret); a non-blank value in ``updates`` for the same field wins.
        Environment-locked, infrastructure-only and unknown fields are ignored.

        Raises ``SetupAlreadyCompletedError`` when ``from_setup`` and setup already
        finished, ``TokenDestinationError`` when a saved token would go to a changed API
        base, ``pydantic.ValidationError`` for invalid settings and ``ConfigStoreError``
        when config.json cannot be written. Nothing changes live when any of them is raised.
        """
        async with self._reload_lock:
            if from_setup and self.settings.is_configured:
                raise SetupAlreadyCompletedError()
            if self.db is None or self._stopped:
                raise RuntimeError("PipeBoard is not running; configuration cannot be applied.")

            stored, touched = await self._next_stored_config(updates, clear)
            merged = merge_config_values(self.env_snapshot, stored)
            self.check_token_destinations(updates, merged)
            new_settings = validate_merged_settings(merged, allow_unconfigured=False)
            # Save the normalized form (e.g. "BASIC" -> "basic", "20" -> 20).
            for name in touched:
                stored[name] = getattr(new_settings, name)

            # Everything above is side-effect free. The commit writes config.json and swaps
            # live state; once started it runs to completion even if this caller is
            # cancelled (e.g. the client disconnects), so disk, app.state and the poller
            # never disagree and no provider client leaks.
            commit = asyncio.ensure_future(self._commit(new_settings, stored))
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                if not commit.done():
                    await asyncio.wait({commit})  # keep holding the reload lock
                # The caller only learns it was cancelled; mark a failed commit's error
                # (e.g. ConfigStoreError) as retrieved so asyncio does not warn about it.
                # The commit may also have failed just before the cancellation arrived. It
                # is still running only if this caller was cancelled again while waiting.
                if commit.done() and not commit.cancelled():
                    error = commit.exception()
                    if error is not None:
                        logger.warning(
                            "Configuration change failed while its request was cancelled: %s",
                            error,
                        )
                raise
            return new_settings

    async def _commit(self, new_settings: Settings, stored: dict[str, Any]) -> None:
        """Persist ``stored`` and switch the live runtime to ``new_settings``."""
        providers, bitbucket_client, poller = self._build_providers(new_settings)
        try:
            await asyncio.to_thread(self.config_store.save, stored)
        except BaseException:
            await self._close_providers(providers, during="aborted reload")
            raise
        self._stored = stored
        if not self.config_store.enabled:
            logger.warning(
                "Configuration persistence is disabled (in-memory database without "
                "CONFIG_PATH); the new settings last until PipeBoard restarts."
            )

        # Order matters (PB-044): retire the old poller, then clear its sync state, then
        # publish. Clearing after publishing could wipe state a manual sync on the *new*
        # poller had already written. The shielded commit (see apply_ui_config) means a
        # cancelled caller cannot stop this half-way, and the `finally` publishes even if a
        # step fails, so app.state always ends up matching config.json.
        old_settings, old_providers, old_poller = self.settings, self.providers, self.poller
        try:
            if old_poller is not None:
                # Cancels in-flight manual syncs (their requests get SyncInterruptedError)
                # and drops any later sync-state writes from this poller.
                try:
                    await old_poller.stop()
                except Exception:
                    logger.exception("Error stopping the previous poller during reload")
            # Before the new poller starts, so it does not restore a stale backoff window.
            await self._clear_stale_state(old_settings, new_settings)
        finally:
            self._publish(new_settings, providers, bitbucket_client, poller)
            # Right after publishing, with no await in between: requests that start from
            # here on can only see the new providers.
            closing = self._retire_providers(old_providers)
            self.setup_token = None
            self.setup_throttle.reset()
            clear_password_cache()
            logging.getLogger().setLevel(resolve_log_level(new_settings.log_level))
            try:
                if closing is not None:
                    await closing
            finally:
                if self.start_poller:
                    poller.start()

        logger.info(
            "%s; providers: %s.",
            "Configuration reloaded" if old_settings.is_configured else "Setup complete",
            ", ".join(p.value for p in new_settings.enabled_providers),
        )

    async def _next_stored_config(
        self,
        updates: Mapping[str, Any],
        clear: Collection[str],
        *,
        base: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], set[str]]:
        """Return the config.json contents after ``updates``/``clear`` and the keys set.

        ``base`` replaces the saved config.json values as the starting point.
        """
        locked = self.env_snapshot.locked_fields
        editable = UI_CONFIG_FIELDS - INFRA_ONLY_FIELDS - locked
        ignored = sorted((set(updates) | set(clear)) & (locked | INFRA_ONLY_FIELDS))
        if ignored:
            logger.info("Ignoring environment-managed settings in UI update: %s", ignored)

        stored = dict(self._stored if base is None else base)
        for name in clear:
            if name not in editable:
                continue
            stored.pop("dashboard_password_hash" if name == "dashboard_password" else name, None)

        touched: set[str] = set()
        for name, value in updates.items():
            if name not in editable or value is None:
                continue
            blank = isinstance(value, str) and not value.strip()
            if name in SECRET_CONFIG_FIELDS:
                if blank:
                    continue  # keep the saved secret
                if name == "dashboard_password":
                    # scrypt is deliberately slow; keep it off the event loop.
                    stored["dashboard_password_hash"] = await asyncio.to_thread(
                        hash_dashboard_password, str(value)
                    )
                    touched.add("dashboard_password_hash")
                    continue
            elif blank:
                stored.pop(name, None)  # fall back to the default
                touched.discard(name)
                continue
            stored[name] = value
            touched.add(name)
        return stored, touched

    def _build_providers(
        self, settings: Settings
    ) -> tuple[dict[ProviderType, CIProvider], BitbucketClient | None, PipelinePoller]:
        """Construct providers and their poller (no network I/O; nothing started)."""
        assert self.db is not None
        providers: dict[ProviderType, CIProvider] = {}
        bitbucket_client: BitbucketClient | None = None
        if settings.bitbucket_enabled:
            bb_provider = BitbucketProvider(settings, transport=self._bitbucket_transport)
            providers[ProviderType.BITBUCKET] = bb_provider
            bitbucket_client = bb_provider.client
        if settings.github_enabled:
            providers[ProviderType.GITHUB] = GitHubProvider(
                settings,
                transport=self._github_transport,
                blob_transport=self._github_blob_transport,
            )
        poller = PipelinePoller(settings, self.db, providers)
        for ptype, provider in providers.items():
            provider.on_rate_limit = poller.make_rate_limit_callback(ptype)
        return providers, bitbucket_client, poller

    def _publish(
        self,
        settings: Settings,
        providers: dict[ProviderType, CIProvider],
        bitbucket_client: BitbucketClient | None,
        poller: PipelinePoller | None,
    ) -> None:
        """Swap the live objects that request handlers read from ``app.state``."""
        self.settings = settings
        self.providers = providers
        self.bitbucket_client = bitbucket_client
        self.poller = poller
        self._state.settings = settings
        self._state.providers = providers
        self._state.bitbucket_client = bitbucket_client
        self._state.poller = poller

    async def _clear_stale_state(self, old: Settings, new: Settings) -> None:
        """Drop sync errors and rate-limit windows that belonged to the old configuration.

        A provider keeps its backoff window only when it stays enabled with the same
        account settings, so changing e.g. the poll interval cannot reset a rate limit.
        ``is_syncing`` is reset too: the old poller's manual syncs were cancelled.
        """
        assert self.db is not None
        keys = ["last_sync_error", "is_syncing"]
        for ptype, fields in _PROVIDER_IDENTITY_FIELDS.items():
            unchanged = (
                ptype in old.enabled_providers
                and ptype in new.enabled_providers
                and all(getattr(old, f) == getattr(new, f) for f in fields)
            )
            if not unchanged:
                keys.append(f"rate_limit_until:{ptype.value}")
                if ptype == ProviderType.BITBUCKET:
                    keys.append(_LEGACY_RATE_LIMIT_KEY)
        for key in keys:
            try:
                await self.db.set_state(key, None)
            except Exception as exc:
                logger.warning("Failed to clear stale sync state '%s': %s", key, exc)

    # ------------------------------------------------------------------
    # Retiring providers without breaking in-flight requests (PB-052)
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def track_request(self) -> AsyncIterator[None]:
        """Keep every provider this request may read open until the request finishes.

        A handler reads ``app.state.providers`` once and may then make several upstream
        calls (pagination, retries, background tasks). Closing those providers mid-way
        would fail the request with a closed-client ``RuntimeError``.
        """
        generation = self._generation
        counts = self._requests_by_generation
        counts[generation] = counts.get(generation, 0) + 1
        try:
            yield
        finally:
            remaining = counts[generation] - 1
            if remaining:
                counts[generation] = remaining
            else:
                del counts[generation]
            closing = self._close_retired_providers()
            if closing is not None:
                # Shielded: a cancelled request must not stop the close half-way.
                await asyncio.shield(closing)

    def _retire_providers(
        self, providers: Mapping[ProviderType, CIProvider]
    ) -> asyncio.Task[None] | None:
        """Start a new generation; close ``providers`` once no request can still hold them.

        Returns the task closing whatever is closable now (``None`` if nothing is).
        """
        retired_generation = self._generation
        self._generation += 1
        if providers:
            self._retired.append(
                _RetiredProviders(retired_generation, dict(providers), time.monotonic())
            )
        return self._close_retired_providers()

    def _close_retired_providers(self, *, force: bool = False) -> asyncio.Task[None] | None:
        """Close retired providers no running request can hold (all of them with ``force``)."""
        if not self._retired:
            return None
        oldest_request = min(self._requests_by_generation, default=None)
        now = time.monotonic()
        due: list[_RetiredProviders] = []
        kept: list[_RetiredProviders] = []
        for retired in self._retired:
            drained = oldest_request is None or oldest_request > retired.generation
            expired = now - retired.retired_at >= RETIRED_PROVIDER_GRACE_SECONDS
            if drained or expired or force:
                due.append(retired)
                if not drained and not force:
                    logger.warning(
                        "Closing the previous %s provider(s) %.0fs after a reload while a "
                        "request that started before it is still running.",
                        ", ".join(p.value for p in retired.providers),
                        now - retired.retired_at,
                    )
            else:
                kept.append(retired)
        if not due:
            return None
        self._retired = kept

        async def close_all() -> None:
            for retired in due:
                await self._close_providers(retired.providers, during="reload")

        task = asyncio.create_task(close_all(), name="pipeboard-close-retired-providers")
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        return task

    @staticmethod
    async def _close_providers(
        providers: Mapping[ProviderType, CIProvider], *, during: str
    ) -> None:
        for ptype, provider in providers.items():
            try:
                await provider.aclose()
            except Exception:
                logger.exception("Error closing %s provider during %s", ptype.value, during)

    def _log_setup_banner(self) -> None:
        # WARNING so the banner shows even with LOG_LEVEL=WARNING.
        lines = [
            "=" * 72,
            "PipeBoard is running in SETUP MODE: no CI provider is configured.",
            "Open PipeBoard in your browser and complete setup at /setup, or set",
            "BITBUCKET_WORKSPACE + BITBUCKET_TOKEN and/or GITHUB_ENABLED=true + GITHUB_TOKEN.",
        ]
        if self.setup_token is None:
            lines.extend(
                [
                    "Setup is open to loopback hosts only; no setup token is required.",
                    # Only the Host header is checked, which non-browser clients can set.
                    "Until setup is done, keep the port off the network (docker run",
                    "-p 127.0.0.1:8000:8000), or set ALLOWED_HOSTS to require a token.",
                ]
            )
        elif self.settings.setup_token:
            lines.append("Setup requires the SETUP_TOKEN configured in the environment.")
        else:
            lines.extend(
                [
                    "Setup is reachable from non-loopback hosts, so it requires this",
                    f"one-time setup token: {self.setup_token}",
                ]
            )
        lines.append("=" * 72)
        for line in lines:
            logger.warning("%s", line)


class RequestTrackingMiddleware:
    """Report HTTP requests to the runtime so a reload waits for them before closing the
    providers they may be using (PB-052). Background tasks run inside the request, so they
    are covered too."""

    def __init__(self, app: ASGIApp, runtime: PipeBoardRuntime) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        async with self.runtime.track_request():
            await self.app(scope, receive, send)
