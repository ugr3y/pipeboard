"""Unit tests for Settings configuration, provider validation, and auth header formatting."""

from __future__ import annotations

import base64

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.models import ProviderType
from tests.conftest import make_settings


def test_bearer_auth_header():
    settings = make_settings(bitbucket_auth_type="bearer", bitbucket_token="tok_123")
    assert settings.bitbucket_auth_header() == "Bearer tok_123"
    assert settings.auth_enabled is False
    assert settings.bitbucket_enabled is True
    assert settings.github_enabled is False
    assert settings.enabled_providers == [ProviderType.BITBUCKET]


def test_basic_auth_header_encodes_user_password():
    settings = make_settings(bitbucket_auth_type="basic", bitbucket_token="alice:app_pass_99")
    expected = base64.b64encode(b"alice:app_pass_99").decode("ascii")
    assert settings.bitbucket_auth_header() == f"Basic {expected}"


def test_basic_auth_header_preserves_pre_encoded_token():
    pre_encoded = base64.b64encode(b"bob:pass").decode("ascii")
    settings = make_settings(bitbucket_auth_type="basic", bitbucket_token=pre_encoded)
    assert settings.bitbucket_auth_header() == f"Basic {pre_encoded}"


def test_invalid_repo_filter_regex_raises():
    with pytest.raises(ValidationError, match="REPO_FILTER_REGEX"):
        make_settings(repo_filter_regex="[unclosed")


def test_dashboard_auth_enabled_when_password_set():
    settings = make_settings(dashboard_password="super-secret")
    assert settings.auth_enabled is True


def test_github_only_settings_without_owner():
    settings = Settings(
        _env_file=None,
        github_token="  ghp_12345  ",
        github_owner_type="  ORG ",
        github_api_base="https://github.enterprise.local/api/v3/",
        database_path=":memory:",
    )  # type: ignore[call-arg]
    assert settings.bitbucket_enabled is False
    assert settings.github_enabled is True
    assert settings.enabled_providers == [ProviderType.GITHUB]
    assert settings.github_token == "ghp_12345"
    assert settings.github_owner == ""
    assert settings.github_owner_type == "org"
    assert settings.github_api_base == "https://github.enterprise.local/api/v3"


def test_hybrid_bitbucket_and_github_settings():
    settings = make_settings(
        github_token="ghp_hybrid",
        github_owner="octo-org",
        webhook_secret="shared-secret",
    )
    assert settings.bitbucket_enabled is True
    assert settings.github_enabled is True
    assert settings.enabled_providers == [ProviderType.BITBUCKET, ProviderType.GITHUB]
    assert settings.effective_github_webhook_secret == "shared-secret"

    override = make_settings(
        github_token="ghp_hybrid",
        webhook_secret="shared-secret",
        github_webhook_secret="gh-only-secret",
    )
    assert override.effective_github_webhook_secret == "gh-only-secret"


def test_settings_validation_requires_at_least_one_provider():
    with pytest.raises(ValidationError, match="At least one CI provider"):
        Settings(_env_file=None, database_path=":memory:")  # type: ignore[call-arg]


def test_settings_validation_rejects_partial_bitbucket_config():
    with pytest.raises(ValidationError, match="Both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN"):
        Settings(
            _env_file=None,
            bitbucket_workspace="acme",
            github_token="ghp_ok",
            database_path=":memory:",
        )  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="Both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN"):
        Settings(
            _env_file=None,
            bitbucket_token="tok_only",
            database_path=":memory:",
        )  # type: ignore[call-arg]


def test_allowed_hosts_default_is_loopback_only():
    settings = Settings(_env_file=None, github_token="ghp", database_path=":memory:")  # type: ignore[call-arg]
    assert settings.parsed_allowed_hosts == ["localhost", "127.0.0.1", "[::1]"]


def test_allowed_hosts_normalizes_and_always_adds_loopback_and_public_origin():
    settings = make_settings(
        allowed_hosts=" Dash.Example.com, *.corp.example ,::1,, dash.example.com",
        public_origin="HTTPS://[2001:db8::1]:443/",
    )
    assert settings.allowed_hosts == "dash.example.com,*.corp.example,[::1]"
    assert settings.public_origin == "https://[2001:db8::1]"
    assert settings.parsed_allowed_hosts == [
        "dash.example.com",
        "*.corp.example",
        "[::1]",
        "localhost",
        "127.0.0.1",
        "[2001:db8::1]",
    ]
    assert make_settings(allowed_hosts="foo, *").parsed_allowed_hosts == ["*"]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("foo.*.bar", "wildcards must look like"),
        ("*example.com", "wildcards must look like"),
        ("*.", "wildcards must look like"),
        ("https://dash.example.com", "without scheme or path"),
        ("dash.example.com/app", "without scheme or path"),
        ("dash.example.com:8000", "omit the port"),
        ("*.corp.example:8000", "omit the port"),
        ("*.corp.example/app", "without scheme or path"),
        ("https://*.corp.example", "without scheme or path"),
    ],
)
def test_allowed_hosts_rejects_malformed_entries_cleanly(value: str, message: str):
    # Validated here so Starlette's bare `assert` never crashes startup (or is skipped under -O).
    with pytest.raises(ValidationError, match=message):
        make_settings(allowed_hosts=value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", ""),
        ("https://pipeboard.example.com/", "https://pipeboard.example.com"),
        ("HTTP://Dash.Example.com:80", "http://dash.example.com"),
        ("https://dash.example.com:8443", "https://dash.example.com:8443"),
    ],
)
def test_public_origin_is_normalized(value: str, expected: str):
    assert make_settings(public_origin=value).public_origin == expected


@pytest.mark.parametrize(
    "value",
    [
        "pipeboard.example.com",
        "ftp://pipeboard.example.com",
        "https://pipeboard.example.com/app",
        "https://pipeboard.example.com?x=1",
        "https://user:pw@pipeboard.example.com",
        "https://pipeboard.example.com:99999",
        # Wildcards would widen the Host allowlist (`https://*` disables it).
        "https://*",
        "https://*.example.com",
    ],
)
def test_public_origin_rejects_non_origin_values(value: str):
    with pytest.raises(ValidationError, match="PUBLIC_ORIGIN"):
        make_settings(public_origin=value)
