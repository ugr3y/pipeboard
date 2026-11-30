"""Persistent UI-managed configuration (``/data/config.json``) and env-precedence merging.

Effective settings resolve as **process env > .env > config.json > defaults**. A non-empty
value from the environment or ``.env`` is authoritative and locks that field in the UI; a
blank value (``VAR=``) counts as unset, so it neither locks the field nor hides config.json.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from app.config import Settings, validate_merged_settings

logger = logging.getLogger(__name__)

CONFIG_SCHEMA_VERSION = 1
CONFIG_FILE_NAME = "config.json"

# Settings an operator may edit from /setup and /settings.
UI_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "bitbucket_workspace",
        "bitbucket_email",
        "bitbucket_token",
        "bitbucket_auth_type",
        "bitbucket_api_base",
        "github_enabled",
        "github_token",
        "github_owner",
        "github_owner_type",
        "github_api_base",
        "github_webhook_secret",
        "poll_interval_active",
        "poll_interval_idle",
        "dashboard_username",
        "dashboard_password",
        "webhook_secret",
        "read_only_mode",
        "repo_filter_regex",
        "log_level",
    }
)

# Never echoed back into HTML; a blank form input keeps the saved value.
SECRET_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "bitbucket_token",
        "github_token",
        "github_webhook_secret",
        "webhook_secret",
        "dashboard_password",
        "dashboard_password_hash",
    }
)

# Deployment/network boundaries: environment only, never read from or written to config.json.
INFRA_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "database_path",
        "config_path",
        "allowed_hosts",
        "public_origin",
        "allow_insecure_api_base",
        "setup_token",
    }
)

# What config.json may hold: the UI fields, with the password stored only as its scrypt hash.
STORED_CONFIG_FIELDS: frozenset[str] = (UI_CONFIG_FIELDS - {"dashboard_password"}) | {
    "dashboard_password_hash"
}

# Setting either password field from the environment manages dashboard auth as a whole.
_PASSWORD_FIELDS: frozenset[str] = frozenset({"dashboard_password", "dashboard_password_hash"})

_SCALAR_TYPES = (str, int, float, bool)


class ConfigStoreError(RuntimeError):
    """config.json is unreadable, corrupt, or uses an unsupported schema (fail fast)."""


def resolve_config_path(config_path: str, database_path: str) -> Path | None:
    """Return where config.json lives, or ``None`` when file persistence is disabled.

    ``CONFIG_PATH`` wins; otherwise the file sits next to the SQLite database. An in-memory
    database (tests) disables persistence unless ``CONFIG_PATH`` is set explicitly.
    """
    if config_path.strip():
        return Path(config_path.strip())
    database_path = database_path.strip() or str(Settings.model_fields["database_path"].default)
    if database_path == ":memory:":
        return None
    return Path(database_path).parent / CONFIG_FILE_NAME


@dataclass(frozen=True)
class EnvConfigSnapshot:
    """Non-blank settings supplied by the process environment and ``.env``, by field name."""

    values: Mapping[str, str] = field(default_factory=dict)
    env_file: Path | None = None

    @property
    def locked_fields(self) -> frozenset[str]:
        """Fields managed by the environment, which the UI must show read-only."""
        locked = set(self.values)
        if locked & _PASSWORD_FIELDS:
            locked |= _PASSWORD_FIELDS
        return frozenset(locked)

    def get(self, name: str, default: str = "") -> str:
        return self.values.get(name, default)


_DEFAULT_ENV_FILE = object()


def read_env_overrides(
    *,
    env_file: str | Path | None | object = _DEFAULT_ENV_FILE,
    environ: Mapping[str, str] | None = None,
) -> EnvConfigSnapshot:
    """Snapshot the settings provided by the environment, process env taking priority.

    Names match case-insensitively like ``Settings`` does. Blank values are skipped at each
    layer, so ``GITHUB_TOKEN=`` in the shell falls through to a value in ``.env``.
    The two password fields are one unit: when the process env sets either, ``.env``
    password values are ignored, so a ``.env`` plaintext password cannot outrank a
    process-env hash. ``env_file=None`` skips ``.env``; the default is ``Settings``' own
    ``.env`` lookup.
    """
    if env_file is _DEFAULT_ENV_FILE:
        env_file = Settings.model_config.get("env_file")
    env_path = Path(env_file) if isinstance(env_file, str | Path) else None
    environ = os.environ if environ is None else environ
    known = Settings.model_fields

    file_values: dict[str, str] = {}
    if env_path is not None and env_path.is_file():
        encoding = Settings.model_config.get("env_file_encoding") or "utf-8"
        for key, value in dotenv_values(env_path, encoding=encoding).items():
            name = key.lower()
            if name in known and value is not None and value.strip():
                file_values[name] = value
    process_values: dict[str, str] = {}
    for key, value in environ.items():
        name = key.lower()
        if name in known and value.strip():
            process_values[name] = value
    if process_values.keys() & _PASSWORD_FIELDS:
        for name in _PASSWORD_FIELDS:
            file_values.pop(name, None)
    return EnvConfigSnapshot(values={**file_values, **process_values}, env_file=env_path)


class ConfigStore:
    """Reads and atomically writes the versioned ``{"version": 1, "settings": {...}}`` file."""

    def __init__(self, path: Path | None) -> None:
        self.path = path

    @classmethod
    def from_env(cls, env: EnvConfigSnapshot) -> ConfigStore:
        """Locate config.json from ``CONFIG_PATH`` / ``DATABASE_PATH`` (both env-only)."""
        return cls(resolve_config_path(env.get("config_path"), env.get("database_path")))

    @property
    def enabled(self) -> bool:
        """Whether settings are persisted to disk (False for in-memory test databases)."""
        return self.path is not None

    def load(self) -> dict[str, Any]:
        """Return the stored settings (``{}`` when the file is missing or persistence is off).

        Infrastructure-only and unknown keys are dropped. Raises ``ConfigStoreError`` for
        unreadable or corrupt files so a damaged config never silently resets to Setup Mode.
        """
        if self.path is None:
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ConfigStoreError(f"Cannot read {self.path}: {exc.strerror or exc}") from exc
        except UnicodeDecodeError:
            raise ConfigStoreError(
                f"{self.path} is not valid UTF-8; fix it or delete it to re-run setup."
            ) from None
        try:
            document = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigStoreError(
                f"{self.path} is not valid JSON (line {exc.lineno}, column {exc.colno}); "
                "fix it or delete it to re-run setup."
            ) from None
        if not isinstance(document, dict):
            raise ConfigStoreError(f"{self.path} must contain a JSON object.")
        version = document.get("version")
        # `type(...) is int` because True == 1 and 1.0 == 1 in Python.
        if type(version) is not int or version != CONFIG_SCHEMA_VERSION:
            raise ConfigStoreError(
                f"{self.path} has unsupported schema version {version!r} "
                f"(expected {CONFIG_SCHEMA_VERSION})."
            )
        # A missing (e.g. misspelled) key must not silently drop back to Setup Mode.
        settings = document.get("settings")
        if not isinstance(settings, dict):
            raise ConfigStoreError(f"{self.path}: 'settings' must be a JSON object.")

        loaded: dict[str, Any] = {}
        for key, value in settings.items():
            if key not in STORED_CONFIG_FIELDS:
                logger.warning("Ignoring unsupported key %r in %s.", key, self.path)
                continue
            if value is None:
                continue
            if not isinstance(value, _SCALAR_TYPES):
                raise ConfigStoreError(f"{self.path}: {key!r} must be a string, number or boolean.")
            loaded[key] = value
        return loaded

    def save(self, values: Mapping[str, Any]) -> None:
        """Atomically replace config.json with ``values`` (no-op when persistence is off).

        Only ``STORED_CONFIG_FIELDS`` are written: infrastructure settings, unknown keys and a
        plaintext ``dashboard_password`` are dropped. The file is created ``0600`` through a
        sibling temp file, fsynced, then renamed over the old one. Non-scalar values raise
        ``ConfigStoreError``, so ``save()`` never writes a file ``load()`` would reject.
        """
        if self.path is None:
            return
        settings = {
            key: value
            for key, value in values.items()
            if key in STORED_CONFIG_FIELDS and value is not None
        }
        for key, value in settings.items():
            if not isinstance(value, _SCALAR_TYPES):
                raise ConfigStoreError(f"Cannot save {key!r}: must be a string, number or boolean.")
        payload = json.dumps(
            {"version": CONFIG_SCHEMA_VERSION, "settings": settings}, indent=2, sort_keys=True
        )
        directory = self.path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigStoreError(f"Cannot create {directory}: {exc.strerror or exc}") from exc

        tmp_path = directory / f".{self.path.name}.{secrets.token_hex(6)}.tmp"
        created = False
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except OSError as exc:
            # Only remove a temp file this call created (never a pre-existing one).
            if created:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise ConfigStoreError(f"Cannot write {self.path}: {exc.strerror or exc}") from exc
        _fsync_directory(directory)


def _fsync_directory(directory: Path) -> None:
    """Persist the rename itself (best effort; not supported on every platform)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def merge_config_values(env: EnvConfigSnapshot, stored: Mapping[str, Any]) -> dict[str, Any]:
    """Overlay environment values on stored ones (process env > .env > config.json)."""
    locked = env.locked_fields
    merged: dict[str, Any] = {
        key: value
        for key, value in stored.items()
        if key in STORED_CONFIG_FIELDS and key not in locked
    }
    merged.update(env.values)
    return merged


def resolve_merged_settings(
    env: EnvConfigSnapshot,
    stored: Mapping[str, Any],
    *,
    allow_unconfigured: bool = False,
) -> Settings:
    """Build validated ``Settings`` from an env snapshot and config.json contents.

    Fields missing from both fall back to defaults. With ``allow_unconfigured=True`` a
    configuration with zero providers is accepted (Setup Mode); partial or invalid provider
    settings still raise ``pydantic.ValidationError``.
    """
    return validate_merged_settings(
        merge_config_values(env, stored), allow_unconfigured=allow_unconfigured
    )
