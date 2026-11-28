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
