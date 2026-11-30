"""Phase 1: config.json persistence, env precedence, and Setup Mode validation."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.config_store import (
    INFRA_ONLY_FIELDS,
    SECRET_CONFIG_FIELDS,
    STORED_CONFIG_FIELDS,
    UI_CONFIG_FIELDS,
    ConfigStore,
    ConfigStoreError,
    EnvConfigSnapshot,
    read_env_overrides,
    resolve_config_path,
    resolve_merged_settings,
)
from app.models import ProviderType
from app.security import hash_dashboard_password

BITBUCKET = {"bitbucket_workspace": "acme", "bitbucket_token": "tok"}


def _env(**values: str) -> EnvConfigSnapshot:
    return EnvConfigSnapshot(values=values)


# ---------------------------------------------------------------------------
# Field sets
# ---------------------------------------------------------------------------


def test_field_sets_cover_every_setting_exactly_once():
    assert UI_CONFIG_FIELDS.isdisjoint(INFRA_ONLY_FIELDS)
    assert UI_CONFIG_FIELDS | INFRA_ONLY_FIELDS | {"dashboard_password_hash"} == set(
        Settings.model_fields
    )
    assert SECRET_CONFIG_FIELDS.issubset(UI_CONFIG_FIELDS | {"dashboard_password_hash"})
    assert "dashboard_password" not in STORED_CONFIG_FIELDS
    assert "dashboard_password_hash" in STORED_CONFIG_FIELDS
    assert STORED_CONFIG_FIELDS.isdisjoint(INFRA_ONLY_FIELDS)


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config_path", "database_path", "expected"),
    [
        ("", "/data/pipeboard.db", Path("/data/config.json")),
        ("", "", Path("/data/config.json")),
        ("", "./data/pipeboard.db", Path("data/config.json")),
        ("/etc/pipeboard/custom.json", "/data/pipeboard.db", Path("/etc/pipeboard/custom.json")),
        ("", ":memory:", None),
        ("/tmp/explicit.json", ":memory:", Path("/tmp/explicit.json")),
    ],
)
def test_resolve_config_path(config_path: str, database_path: str, expected: Path | None):
    assert resolve_config_path(config_path, database_path) == expected


def test_store_from_env_uses_env_only_paths(tmp_path: Path):
    db = tmp_path / "pb.db"
    assert ConfigStore.from_env(_env(database_path=str(db))).path == tmp_path / "config.json"
    assert ConfigStore.from_env(_env(database_path=":memory:")).enabled is False


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------


def test_save_and_load_round_trip_with_0600_permissions(tmp_path: Path):
    path = tmp_path / "nested" / "config.json"
    store = ConfigStore(path)
    store.save({**BITBUCKET, "poll_interval_idle": 300, "read_only_mode": True})

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    document = json.loads(path.read_text())
    assert document["version"] == 1
    assert document["settings"]["poll_interval_idle"] == 300
    assert store.load() == {**BITBUCKET, "poll_interval_idle": 300, "read_only_mode": True}
    # No temp files left behind.
    assert [p.name for p in path.parent.iterdir()] == ["config.json"]


def test_save_strips_infra_unknown_and_plaintext_password(tmp_path: Path):
    store = ConfigStore(tmp_path / "config.json")
    store.save(
        {
            **BITBUCKET,
            "dashboard_password": "hunter2",
            "dashboard_password_hash": "scrypt$hash",
            "database_path": "/elsewhere.db",
            "allowed_hosts": "*",
            "setup_token": "tok",
            "surprise": "x",
            "github_owner": None,
        }
    )
    raw = (tmp_path / "config.json").read_text()
    assert "hunter2" not in raw
    assert set(json.loads(raw)["settings"]) == {
        "bitbucket_workspace",
        "bitbucket_token",
        "dashboard_password_hash",
    }


def test_save_is_atomic_when_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "config.json"
    store = ConfigStore(path)
    store.save(BITBUCKET)

    def boom(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(ConfigStoreError, match="No space left"):
        store.save({**BITBUCKET, "bitbucket_workspace": "changed"})
    monkeypatch.undo()

    assert store.load() == BITBUCKET
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_save_replaces_existing_file_permissions(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text('{"version": 1, "settings": {}}')
    path.chmod(0o644)
    ConfigStore(path).save(BITBUCKET)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_load_missing_file_returns_empty(tmp_path: Path):
    assert ConfigStore(tmp_path / "absent.json").load() == {}


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "not valid JSON"),
        ("[]", "must contain a JSON object"),
        ('{"settings": {}}', "unsupported schema version None"),
        ('{"version": 2, "settings": {}}', "unsupported schema version 2"),
        # True == 1 and 1.0 == 1 in Python; neither is schema version 1.
        ('{"version": true, "settings": {}}', "unsupported schema version True"),
        ('{"version": 1.0, "settings": {}}', "unsupported schema version 1.0"),
        ('{"version": "1", "settings": {}}', "unsupported schema version '1'"),
        # A missing or misspelled key must not silently fall back to Setup Mode.
        ('{"version": 1}', "'settings' must be a JSON object"),
        ('{"version": 1, "setting": {"bitbucket_workspace": "acme"}}', "'settings' must be"),
        ('{"version": 1, "settings": null}', "'settings' must be a JSON object"),
        ('{"version": 1, "settings": []}', "'settings' must be a JSON object"),
        ('{"version": 1, "settings": {"github_owner": ["x"]}}', "must be a string"),
    ],
)
def test_load_corrupt_file_fails_fast(tmp_path: Path, content: str, message: str):
    path = tmp_path / "config.json"
    path.write_text(content)
    with pytest.raises(ConfigStoreError, match=message):
        ConfigStore(path).load()


def test_load_non_utf8_file_fails_fast(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_bytes(b'{"version": 1, "settings": {"github_owner": "\xff\xfe"}}')
    with pytest.raises(ConfigStoreError, match="not valid UTF-8"):
        ConfigStore(path).load()


def test_save_rejects_values_load_would_reject(tmp_path: Path):
    store = ConfigStore(tmp_path / "config.json")
    with pytest.raises(ConfigStoreError, match="'github_owner'"):
        store.save({**BITBUCKET, "github_owner": ["octo"]})
    assert not (tmp_path / "config.json").exists()


def test_save_never_deletes_a_temp_path_it_did_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import app.config_store as config_store

    monkeypatch.setattr(config_store.secrets, "token_hex", lambda _n: "fixed")
    squatter = tmp_path / ".config.json.fixed.tmp"
    squatter.write_text("not ours")
    with pytest.raises(ConfigStoreError, match="Cannot write"):
        ConfigStore(tmp_path / "config.json").save(BITBUCKET)
    assert squatter.read_text() == "not ours"


def test_load_ignores_infra_unknown_and_plaintext_password_keys(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "settings": {
                    **BITBUCKET,
                    "database_path": "/tmp/hijack.db",
                    "allowed_hosts": "*",
                    "dashboard_password": "plain",
                    "future_field": 1,
                    "github_owner": None,
                },
            }
        )
    )
    assert ConfigStore(path).load() == BITBUCKET


def test_disabled_store_never_touches_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    store = ConfigStore(None)
    store.save(BITBUCKET)
    assert store.load() == {}
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Environment snapshot
# ---------------------------------------------------------------------------


def test_read_env_overrides_process_env_beats_env_file(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "BITBUCKET_WORKSPACE=from-file\n"
        "POLL_INTERVAL_IDLE=400\n"
        "GITHUB_TOKEN=\n"  # blank: not set
        "LOG_LEVEL\n"  # no '=': not set
        "UNRELATED=1\n"
    )
    snapshot = read_env_overrides(
        env_file=env_file,
        environ={"bitbucket_workspace": "from-process", "PATH": "/bin", "DASHBOARD_PASSWORD": ""},
    )
    assert snapshot.values == {"bitbucket_workspace": "from-process", "poll_interval_idle": "400"}
    assert snapshot.locked_fields == {"bitbucket_workspace", "poll_interval_idle"}
    assert snapshot.env_file == env_file


def test_blank_process_env_falls_through_to_env_file(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("DASHBOARD_PASSWORD=from-file\n")
    snapshot = read_env_overrides(env_file=env_file, environ={"DASHBOARD_PASSWORD": "  "})
    assert snapshot.values == {"dashboard_password": "from-file"}


def test_read_env_overrides_without_env_file(tmp_path: Path):
    assert read_env_overrides(env_file=None, environ={}).values == {}
    assert read_env_overrides(env_file=tmp_path / "missing", environ={}).values == {}


def test_read_env_overrides_defaults_to_process_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("REPO_FILTER_REGEX", "^api-")
    assert read_env_overrides(env_file=None).values == {"repo_filter_regex": "^api-"}


def test_process_env_password_hash_outranks_env_file_plaintext(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("DASHBOARD_PASSWORD=from-file\nDASHBOARD_USERNAME=ops\n")
    stored_hash = hash_dashboard_password("from-process")
    snapshot = read_env_overrides(
        env_file=env_file, environ={"DASHBOARD_PASSWORD_HASH": stored_hash}
    )
    assert snapshot.values == {"dashboard_password_hash": stored_hash, "dashboard_username": "ops"}

    # Without a process-env password, .env still supplies it.
    snapshot = read_env_overrides(env_file=env_file, environ={})
    assert snapshot.values["dashboard_password"] == "from-file"


def test_env_password_locks_both_password_fields():
    assert _env(dashboard_password="x").locked_fields == {
        "dashboard_password",
        "dashboard_password_hash",
    }
    assert "dashboard_password" in _env(dashboard_password_hash="scrypt$...").locked_fields


# ---------------------------------------------------------------------------
# Precedence: process env > .env > config.json > defaults
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("process", "dotenv", "stored", "expected"),
    [
        (None, None, None, 180),
        (None, None, 300, 300),
        (None, "400", 300, 400),
        ("500", "400", 300, 500),
        ("500", None, None, 500),
        ("", "400", 300, 400),  # blank process value does not lock
        ("", "", 300, 300),  # blank everywhere falls through to config.json
        ("", "", None, 180),
    ],
)
def test_precedence_matrix(
    tmp_path: Path,
    process: str | None,
    dotenv: str | None,
    stored: int | None,
    expected: int,
):
    env_file = tmp_path / ".env"
    env_file.write_text(f"POLL_INTERVAL_IDLE={dotenv}\n" if dotenv is not None else "")
    environ = {"POLL_INTERVAL_IDLE": process} if process is not None else {}
    snapshot = read_env_overrides(env_file=env_file, environ=environ)
    stored_values = {**BITBUCKET, **({"poll_interval_idle": stored} if stored else {})}

    settings = resolve_merged_settings(snapshot, stored_values)
    assert settings.poll_interval_idle == expected
    assert ("poll_interval_idle" in snapshot.locked_fields) == bool(process or dotenv)


def test_merged_settings_ignore_cwd_env_file_and_unlisted_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Validation uses only the snapshot; it must not re-read os.environ or ./.env."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("LOG_LEVEL=DEBUG\n")
    monkeypatch.setenv("REPO_FILTER_REGEX", "^leak")
    settings = resolve_merged_settings(_env(), BITBUCKET)
    assert settings.log_level == "INFO"
    assert settings.repo_filter_regex == ".*"
    assert isinstance(settings, Settings)


def test_env_values_override_and_infra_keys_never_come_from_store():
    settings = resolve_merged_settings(
        _env(bitbucket_workspace="env-ws", database_path=":memory:"),
        {**BITBUCKET, "database_path": "/stored.db", "allowed_hosts": "*"},
    )
    assert settings.bitbucket_workspace == "env-ws"
    assert settings.bitbucket_token == "tok"
    assert settings.database_path == ":memory:"
    assert settings.allowed_hosts == "localhost,127.0.0.1"


def test_env_password_overrides_stored_hash():
    stored = {**BITBUCKET, "dashboard_password_hash": hash_dashboard_password("ui-pass")}
    settings = resolve_merged_settings(_env(dashboard_password="env-pass"), stored)
    assert settings.dashboard_password == "env-pass"
    assert settings.dashboard_password_hash == ""
    assert settings.auth_enabled is True

    from_store = resolve_merged_settings(_env(), stored)
    assert from_store.dashboard_password == ""
    assert from_store.dashboard_password_hash.startswith("scrypt$")
    assert from_store.auth_enabled is True


def test_corrupt_stored_password_hash_fails_fast_without_echoing_it():
    with pytest.raises(ValidationError, match="DASHBOARD_PASSWORD_HASH") as excinfo:
        resolve_merged_settings(_env(), {**BITBUCKET, "dashboard_password_hash": "md5$deadbeef"})
    assert "deadbeef" not in str(excinfo.value)


def test_invalid_stored_value_fails_fast():
    with pytest.raises(ValidationError, match="REPO_FILTER_REGEX"):
        resolve_merged_settings(_env(), {**BITBUCKET, "repo_filter_regex": "[unclosed"})


# ---------------------------------------------------------------------------
# allow_unconfigured (Setup Mode) validation
# ---------------------------------------------------------------------------


def test_zero_providers_allowed_only_with_allow_unconfigured():
    settings = resolve_merged_settings(_env(), {}, allow_unconfigured=True)
    assert settings.is_configured is False
    assert settings.enabled_providers == []

    with pytest.raises(ValidationError, match="At least one CI provider"):
        resolve_merged_settings(_env(), {})
    # Direct construction stays strict.
    with pytest.raises(ValidationError, match="At least one CI provider"):
        Settings(_env_file=None, database_path=":memory:")  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"bitbucket_workspace": "acme"}, "Both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN"),
        ({"bitbucket_token": "tok"}, "Both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN"),
        ({"github_enabled": "true"}, "GITHUB_ENABLED=true requires GITHUB_TOKEN"),
        ({"github_token": "ghp_x"}, "set GITHUB_ENABLED=true"),
        ({"repo_filter_regex": "[bad"}, "REPO_FILTER_REGEX"),
        ({"github_api_base": "http://ghes.local"}, "ALLOW_INSECURE_API_BASE"),
    ],
)
def test_allow_unconfigured_still_rejects_partial_or_invalid_config(
    values: dict[str, str], message: str
):
    with pytest.raises(ValidationError, match=message):
        resolve_merged_settings(_env(**values), {}, allow_unconfigured=True)


def test_allow_unconfigured_accepts_complete_providers():
    settings = resolve_merged_settings(
        _env(github_enabled="true", github_token="ghp_x"), BITBUCKET, allow_unconfigured=True
    )
    assert settings.is_configured is True
    assert settings.enabled_providers == [ProviderType.BITBUCKET, ProviderType.GITHUB]


# ---------------------------------------------------------------------------
# Settings properties
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"allowed_hosts": "localhost,::1"}, True),
        ({"allowed_hosts": ""}, True),
        ({"allowed_hosts": "pipeboard.lan"}, False),
        ({"allowed_hosts": "192.168.1.20"}, False),
        ({"allowed_hosts": "*"}, False),
        ({"public_origin": "https://pipeboard.example.com"}, False),
        ({"public_origin": "http://localhost:8000"}, False),
        # The setup token is a separate signal handled by the runtime.
        ({"setup_token": "explicit"}, True),
    ],
)
def test_is_loopback_only(overrides: dict[str, str], expected: bool):
    settings = resolve_merged_settings(_env(**overrides), {}, allow_unconfigured=True)
    assert settings.is_loopback_only is expected


def test_new_infra_fields_are_stripped():
    settings = resolve_merged_settings(
        _env(setup_token="  abc  ", config_path=" /data/c.json "), {}, allow_unconfigured=True
    )
    assert settings.setup_token == "abc"
    assert settings.config_path == "/data/c.json"
