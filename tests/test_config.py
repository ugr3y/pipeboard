"""Unit tests for Settings configuration, provider validation, and auth header formatting."""

from __future__ import annotations

import base64
import logging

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


def test_basic_auth_header_joins_email_and_api_token():
    settings = make_settings(
        bitbucket_auth_type="basic",
        bitbucket_email=" dev@example.com ",
        bitbucket_token="ATATT3xFfGF0-api_token",
    )
    assert settings.bitbucket_email == "dev@example.com"
    expected = base64.b64encode(b"dev@example.com:ATATT3xFfGF0-api_token").decode("ascii")
    assert settings.bitbucket_auth_header() == f"Basic {expected}"


@pytest.mark.parametrize("token", ["ATATT3xFfGF0\u200b", "ATATT3xFfGF0\u00e9"])
def test_api_token_joined_to_bitbucket_email_must_be_printable_ascii(token: str):
    """An invisible pasted character would be encoded into the credential and fail as a
    401, so the token gets the same check as the email."""
    with pytest.raises(ValidationError, match="BITBUCKET_TOKEN contains invalid characters"):
        make_settings(
            bitbucket_auth_type="basic", bitbucket_email="dev@example.com", bitbucket_token=token
        )


def test_bitbucket_email_with_bearer_auth_is_rejected():
    """Bearer is the default, so an env API token without BITBUCKET_AUTH_TYPE=basic would
    otherwise be sent as a Bearer token and fail as a 401."""
    with pytest.raises(ValidationError, match="BITBUCKET_AUTH_TYPE=basic"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            bitbucket_workspace="acme",
            bitbucket_email="dev@example.com",
            bitbucket_token="ATATT3xFfGF0-api_token",
            database_path=":memory:",
        )


@pytest.mark.parametrize("token", ["ATATT3xFfGF0-api_token", "ATATT3xFfGF0abcdEFGH"])
def test_basic_api_token_without_email_is_rejected(token: str):
    """A bare API token used to be sent as if base64-encoded and fail with a 401."""
    with pytest.raises(ValidationError) as exc_info:
        make_settings(bitbucket_auth_type="basic", bitbucket_token=token)
    message = str(exc_info.value)
    assert "BITBUCKET_EMAIL" in message
    assert token not in message


@pytest.mark.parametrize(
    "token",
    [
        "dev@example.com:api_token",
        base64.b64encode(b"dev@example.com:api_token").decode("ascii"),
    ],
)
def test_basic_token_with_email_and_bitbucket_email_is_rejected(token: str):
    """An email in both places, including a saved pre-encoded pair, would be encoded twice."""
    with pytest.raises(ValidationError, match="already includes an email") as exc_info:
        make_settings(
            bitbucket_auth_type="basic", bitbucket_email="dev@example.com", bitbucket_token=token
        )
    assert token not in str(exc_info.value)


@pytest.mark.parametrize(
    "email",
    [
        "dev",
        "@",
        "@example.com",
        "dev@",
        "a@b@example.com",
        "dev@example.com:x",
        "dev @example.com",
        "dev\u200b@example.com",
        "dév@example.com",
    ],
)
def test_invalid_bitbucket_email_is_rejected(email: str):
    with pytest.raises(ValidationError, match="Invalid BITBUCKET_EMAIL"):
        make_settings(
            bitbucket_auth_type="basic", bitbucket_email=email, bitbucket_token="api_token"
        )


@pytest.mark.parametrize(
    "value",
    [
        "acme",
        " acme/ ",
        "bitbucket.org/acme",
        "https://bitbucket.org/acme/",
        "HTTPS://www.Bitbucket.org/acme/svc-api/src/main?at=main#readme",
        "https://dev@bitbucket.org/acme/svc-api.git",
    ],
)
def test_bitbucket_workspace_url_is_trimmed_to_slug(value: str):
    """PB-055: a pasted workspace URL is saved as its slug instead of breaking every sync."""
    assert make_settings(bitbucket_workspace=value).bitbucket_workspace == "acme"


@pytest.mark.parametrize(
    "value",
    [
        "https://bitbucket.org/",
        "acme/svc-api",
        "git@bitbucket.org:acme/svc-api.git",
        "https://example.com/acme",
        "ac me",
        "..",
        "https://bitbucket.org/dashboard/overview",
        "bitbucket.org/account/settings/",
        "https://bitbucket.org/Workspaces",
        "acme\u200b",
        "ac\x00me",
        "https://bitbucket.org/acme\x7f/",
    ],
)
def test_bitbucket_workspace_rejects_non_slugs(value: str):
    with pytest.raises(ValidationError, match="Invalid BITBUCKET_WORKSPACE"):
        make_settings(bitbucket_workspace=value)


def test_invalid_repo_filter_regex_raises():
    with pytest.raises(ValidationError, match="REPO_FILTER_REGEX"):
        make_settings(repo_filter_regex="[unclosed")


def test_dashboard_auth_enabled_when_password_set():
    settings = make_settings(dashboard_password="super-secret")
    assert settings.auth_enabled is True


def test_github_only_settings_without_owner():
    settings = Settings(
        _env_file=None,
        github_enabled=True,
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
        github_enabled=True,
        github_token="ghp_hybrid",
        github_owner="octo-org",
        webhook_secret="shared-secret",
    )
    assert settings.bitbucket_enabled is True
    assert settings.github_enabled is True
    assert settings.enabled_providers == [ProviderType.BITBUCKET, ProviderType.GITHUB]
    assert settings.effective_github_webhook_secret == "shared-secret"

    override = make_settings(
        github_enabled=True,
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
            github_enabled=True,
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
    settings = Settings(
        _env_file=None, github_enabled=True, github_token="ghp", database_path=":memory:"
    )  # type: ignore[call-arg]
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


# ---------------------------------------------------------------------------
# Batch 4: GITHUB_ENABLED opt-in (PB-015), blank values (PB-017), API bases (PB-018)
# ---------------------------------------------------------------------------


def test_github_token_alone_does_not_enable_github():
    settings = make_settings(github_token="ghp_from_host")
    assert settings.github_enabled is False
    assert settings.enabled_providers == [ProviderType.BITBUCKET]


def test_host_github_token_overriding_blank_env_file_does_not_enable_github(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """Process env beats .env, so `GITHUB_TOKEN=` in .env cannot blank out a shell token."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "BITBUCKET_WORKSPACE=acme\nBITBUCKET_TOKEN=tok\nGITHUB_TOKEN=\nDATABASE_PATH=:memory:\n"
    )
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_exported_by_gh_cli")

    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings.github_token == "ghp_exported_by_gh_cli"
    assert settings.github_enabled is False
    assert settings.enabled_providers == [ProviderType.BITBUCKET]


def test_blank_github_enabled_is_false(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "BITBUCKET_WORKSPACE=acme\nBITBUCKET_TOKEN=tok\nGITHUB_ENABLED=\nGITHUB_TOKEN=ghp\n"
    )
    assert Settings(_env_file=env_file).github_enabled is False  # type: ignore[call-arg]
    assert make_settings(github_enabled="  ", github_token="ghp").github_enabled is False


def test_github_enabled_requires_token():
    with pytest.raises(ValidationError, match="GITHUB_ENABLED=true requires GITHUB_TOKEN"):
        make_settings(github_enabled=True)
    with pytest.raises(ValidationError, match="GITHUB_ENABLED=true requires GITHUB_TOKEN"):
        make_settings(github_enabled=True, github_token="   ")


def test_github_only_token_without_opt_in_names_github_enabled():
    with pytest.raises(ValidationError, match="set GITHUB_ENABLED=true") as excinfo:
        Settings(_env_file=None, github_token="ghp_only", database_path=":memory:")  # type: ignore[call-arg]
    assert "At least one CI provider" not in str(excinfo.value)


def test_empty_disabled_provider_variables_start_cleanly(tmp_path):
    bitbucket_only = tmp_path / "bitbucket.env"
    bitbucket_only.write_text(
        "BITBUCKET_WORKSPACE=acme\nBITBUCKET_TOKEN=tok\nBITBUCKET_API_BASE=\n"
        "GITHUB_ENABLED=\nGITHUB_TOKEN=\nGITHUB_OWNER=\nGITHUB_OWNER_TYPE=\nGITHUB_API_BASE=\n"
        "GITHUB_WEBHOOK_SECRET=\nALLOW_INSECURE_API_BASE=\n"
    )
    settings = Settings(_env_file=bitbucket_only)  # type: ignore[call-arg]
    assert settings.enabled_providers == [ProviderType.BITBUCKET]
    assert settings.github_owner_type == "auto"
    assert settings.github_api_base == "https://api.github.com"
    assert settings.bitbucket_api_base == "https://api.bitbucket.org/2.0"
    assert settings.allow_insecure_api_base is False

    github_only = tmp_path / "github.env"
    github_only.write_text(
        "BITBUCKET_WORKSPACE=\nBITBUCKET_TOKEN=\nBITBUCKET_AUTH_TYPE=\nBITBUCKET_API_BASE=\n"
        "GITHUB_ENABLED=true\nGITHUB_TOKEN=ghp\n"
        "POLL_INTERVAL_ACTIVE=\nPOLL_INTERVAL_IDLE=\nALLOWED_HOSTS=\nDASHBOARD_USERNAME=\n"
        "READ_ONLY_MODE=\nDATABASE_PATH=\nREPO_FILTER_REGEX=\nLOG_LEVEL=\n"
    )
    settings = Settings(_env_file=github_only)  # type: ignore[call-arg]
    assert settings.enabled_providers == [ProviderType.GITHUB]
    assert settings.bitbucket_auth_type == "bearer"
    assert settings.poll_interval_active == 15
    assert settings.poll_interval_idle == 180
    assert settings.allowed_hosts == "localhost,127.0.0.1"
    assert settings.dashboard_username == "admin"
    assert settings.read_only_mode is False
    assert settings.database_path == "/data/pipeboard.db"
    assert settings.repo_filter_regex == ".*"
    assert settings.log_level == "INFO"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("debug", "DEBUG"),
        (" Info ", "INFO"),
        ("WARNING", "WARNING"),
        ("warn", "WARNING"),
        ("error", "ERROR"),
        ("critical", "CRITICAL"),
        ("fatal", "CRITICAL"),
    ],
)
def test_log_level_is_normalized(value: str, expected: str) -> None:
    assert make_settings(log_level=value).log_level == expected


@pytest.mark.parametrize("value", ["basic_format", "NOTSET", "verbose", "10", "debug info"])
def test_log_level_rejects_unknown_names(value: str) -> None:
    # BASIC_FORMAT is a logging attribute but not a level; NOTSET on root logs everything.
    with pytest.raises(ValidationError, match="Invalid LOG_LEVEL"):
        make_settings(log_level=value)


@pytest.mark.parametrize("bad", ["\u200b", "\u00e9", "\x00", "\n", "\x7f"])
def test_tokens_sent_in_headers_must_be_printable_ascii(bad: str) -> None:
    # PB-053: httpx cannot send these in a header, so building the provider crashed with a
    # 500 instead of a validation error. The token itself is never echoed.
    token = f"secret{bad}token"
    for overrides, name in (
        ({"bitbucket_token": token, "bitbucket_auth_type": "bearer"}, "BITBUCKET_TOKEN"),
        ({"bitbucket_token": token, "bitbucket_auth_type": "basic"}, "BITBUCKET_TOKEN"),
        (
            {
                "bitbucket_workspace": "",
                "bitbucket_token": "",
                "github_enabled": True,
                "github_token": token,
            },
            "GITHUB_TOKEN",
        ),
    ):
        with pytest.raises(ValidationError, match=f"{name} contains invalid characters") as exc:
            make_settings(**overrides)
        assert token not in str(exc.value)


def test_token_character_rules_only_cover_what_is_sent_as_is() -> None:
    # A Basic user:secret token is base64-encoded (UTF-8) before it goes in the header.
    settings = make_settings(
        bitbucket_token="j\u00f6rg@example.com:secret", bitbucket_auth_type="basic"
    )
    assert settings.bitbucket_auth_header().isascii()
    # A GitHub token is never sent while GitHub is disabled.
    assert not make_settings(github_token="ghp_\u200b").github_enabled
    # Printable ASCII, spaces included, is accepted.
    make_settings(bitbucket_token="abc ~!@#$%^&*()_+{}|:\"<>?", bitbucket_auth_type="bearer")


@pytest.mark.parametrize(
    "value",
    [
        "ftp://github.example.com/api/v3",
        "github.example.com/api/v3",
        "https://",
        "https:///api/v3",
        "https://github.example.com:99999/api/v3",
        "https://github.example.com:abc/api/v3",
        "https://github.example.com/api/v3?per_page=100",
        "https://github.example.com/api/v3#frag",
        "https://github.example.com/api/v3;params",
        # Bare delimiters parse as empty components but would swallow appended endpoint paths.
        "https://api.github.com?",
        "https://api.github.com/#",
        "https://github.example.com/api/v3;",
        "https://github.example.com:0/api/v3",
        "https://[::1",
        "https://[invalid]/api",
        "https://api.github.com\n/v3",
        "https://api github.com/v3",
        "https://api.github.com/v3\x00",
        # PB-046: urlparse takes anything up to the next "/" as the host.
        "https://<b>x</b>",
        "https://<script>alert(1)</script>/api",
        "https://api.github.com\\v3",
        "https://api%2egithub.com/v3",
        "https://under_score.example.com/api",
        "https://-leading-hyphen.example.com/api",
        "https://api..github.com/v3",
    ],
)
def test_api_base_rejects_invalid_urls(value: str):
    with pytest.raises(ValidationError, match="Invalid GITHUB_API_BASE"):
        make_settings(github_api_base=value)
    with pytest.raises(ValidationError, match="Invalid BITBUCKET_API_BASE"):
        make_settings(bitbucket_api_base=value)


@pytest.mark.parametrize(
    "value",
    [
        "https://user:s3cr3t-token@github.example.com/api/v3",
        # Scheme-less: parses with scheme "user" and an empty netloc.
        "user:s3cr3t-token@github.example.com/api/v3",
        "ftp://user:s3cr3t-token@github.example.com",
    ],
)
def test_api_base_rejects_credentials_without_echoing_them(value: str):
    with pytest.raises(ValidationError, match="credentials in the URL") as excinfo:
        make_settings(github_api_base=value)
    assert "s3cr3t-token" not in str(excinfo.value)


def test_api_base_rejects_http_unless_insecure_opt_in():
    with pytest.raises(ValidationError, match="ALLOW_INSECURE_API_BASE"):
        make_settings(github_api_base="http://ghes.local/api/v3")
    with pytest.raises(ValidationError, match="ALLOW_INSECURE_API_BASE"):
        make_settings(bitbucket_api_base="http://localhost:9000/2.0")

    settings = make_settings(
        github_api_base="http://ghes.local:8080/api/v3/",
        bitbucket_api_base="HTTP://localhost:9000/2.0",
        allow_insecure_api_base=True,
    )
    assert settings.github_api_base == "http://ghes.local:8080/api/v3"
    assert settings.bitbucket_api_base == "HTTP://localhost:9000/2.0"
    # The opt-in still rejects non-HTTP schemes.
    with pytest.raises(ValidationError, match="Invalid GITHUB_API_BASE"):
        make_settings(github_api_base="ftp://ghes.local", allow_insecure_api_base=True)


def test_api_base_accepts_https_enterprise_url_with_port():
    settings = make_settings(github_api_base=" https://GHES.example.com:8443/api/v3/ ")
    assert settings.github_api_base == "https://GHES.example.com:8443/api/v3"
    ipv6 = make_settings(github_api_base="https://[::1]:8443/api/v3")
    assert ipv6.github_api_base == "https://[::1]:8443/api/v3"


@pytest.mark.parametrize(
    "value",
    [
        "https://10.0.0.5/api/v3",
        "https://localhost:9000/2.0",
        "https://api.github.com./",  # fully qualified, with the root dot
        "https://bücher.example/api/v3",  # internationalized name (IDNA)
        "https://xn--bcher-kva.example/api/v3",
    ],
)
def test_api_base_accepts_ip_literals_and_dns_names(value: str):
    """PB-046: the host check accepts every valid DNS name and IP literal form."""
    assert make_settings(github_api_base=value).github_api_base == value.rstrip("/")


def test_startup_logs_explain_github_state(caplog: pytest.LogCaptureFixture):
    from app.main import create_app

    with caplog.at_level(logging.INFO, logger="app.main"):
        create_app(settings=make_settings(github_token="ghp_host"), start_poller=False)
    assert "set GITHUB_ENABLED=true" in caplog.text
    assert "without GITHUB_OWNER" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.main"):
        create_app(
            settings=make_settings(github_enabled=True, github_token="ghp"), start_poller=False
        )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("without GITHUB_OWNER" in r.getMessage() for r in warnings)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.main"):
        create_app(
            settings=make_settings(github_enabled=True, github_token="ghp", github_owner="octo"),
            start_poller=False,
        )
    assert "GITHUB" not in caplog.text


def test_validation_errors_do_not_include_secret_input():
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            _env_file=None,
            github_token="ghp_supersecretvalue",
            github_api_base="https://user:s3cr3t-token@github.example.com/api/v3",
            dashboard_password="hunter2",
            database_path=":memory:",
        )  # type: ignore[call-arg]
    message = str(excinfo.value)
    assert "credentials in the URL" in message
    for secret in ("ghp_", "s3cr3t", "hunter2"):
        assert secret not in message
