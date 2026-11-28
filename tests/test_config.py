"""Unit tests for Settings configuration and auth header formatting."""

from __future__ import annotations

import base64

import pytest
from pydantic import ValidationError

from tests.conftest import make_settings


def test_bearer_auth_header():
    settings = make_settings(bitbucket_auth_type="bearer", bitbucket_token="tok_123")
    assert settings.bitbucket_auth_header() == "Bearer tok_123"
    assert settings.auth_enabled is False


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
