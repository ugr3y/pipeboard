"""Application configuration loaded from environment variables and .env files."""

from __future__ import annotations

import base64
import ipaddress
import re
from collections.abc import Mapping
from functools import cached_property
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.models import ProviderType

# Always accepted by the Host allowlist: the Docker HEALTHCHECK calls 127.0.0.1, and a
# DNS-rebinding browser sends the attacker's domain as Host, never a loopback name.
LOOPBACK_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")


def _normalize_allowed_host(entry: str) -> str:
    """Validate one ALLOWED_HOSTS entry and return it in Starlette's host format."""
    host = entry.strip().lower()
    if host == "*":
        return host
    if "://" in host or "/" in host:
        raise ValueError(
            f"Invalid ALLOWED_HOSTS entry {entry!r}: use a bare hostname without scheme or path "
            "(set PUBLIC_ORIGIN for a full URL)."
        )
    if "*" in host:
        if not host.startswith("*.") or "*" in host[1:] or len(host) <= 2:
            raise ValueError(
                f"Invalid ALLOWED_HOSTS entry {entry!r}: wildcards must look like '*.example.com'."
            )
        if ":" in host:
            raise ValueError(
                f"Invalid ALLOWED_HOSTS entry {entry!r}: omit the port (hosts are matched by name)."
            )
        return host
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        if isinstance(ipaddress.ip_address(bare), ipaddress.IPv6Address):
            return f"[{bare}]"
    except ValueError:
        pass
    if ":" in host:
        raise ValueError(
            f"Invalid ALLOWED_HOSTS entry {entry!r}: omit the port (hosts are matched by name)."
        )
    return host


def _host_for_allowlist(hostname: str) -> str:
    """Return a URL hostname in Starlette's Host format (IPv6 literals keep brackets)."""
    return f"[{hostname}]" if ":" in hostname else hostname


# Accepted LOG_LEVEL values (case-insensitive), stored by their canonical name. NOTSET is
# excluded: on the root logger it means "log everything", which is never what is meant.
LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LOG_LEVEL_ALIASES: dict[str, str] = {
    **{name: name for name in LOG_LEVELS},
    "WARN": "WARNING",
    "FATAL": "CRITICAL",
}

# Settings with a non-empty default, where an empty value (``VAR=``) means "use the default"
# instead of failing validation (or, for DATABASE_PATH, silently using a temporary database).
# Secrets are not listed: their default is already empty.
_BLANK_MEANS_DEFAULT: tuple[str, ...] = (
    "bitbucket_auth_type",
    "bitbucket_api_base",
    "github_enabled",
    "github_owner_type",
    "github_api_base",
    "allow_insecure_api_base",
    "poll_interval_active",
    "poll_interval_idle",
    "allowed_hosts",
    "dashboard_username",
    "read_only_mode",
    "database_path",
    "repo_filter_regex",
    "log_level",
)


def _is_header_safe(token: str) -> bool:
    """Whether ``token`` can be sent verbatim in an HTTP header: printable ASCII only."""
    return all(" " <= char <= "~" for char in token)


# A bitbucket.org web or HTTPS clone URL, up to the start of its path.
_BITBUCKET_WEB_URL = re.compile(
    r"^(?:https?://)?(?:[^/@]+@)?(?:www\.)?bitbucket\.org(?::\d+)?(?:/|$)", re.IGNORECASE
)
# Characters that can never appear in a workspace slug but do in URLs, SSH remotes
# (``git@bitbucket.org:acme/repo.git``) and pasted text.
_INVALID_WORKSPACE_CHARS = frozenset("/\\:@?#%")
# First path segments of bitbucket.org pages that are not a workspace (Bitbucket reserves
# these names), so a pasted dashboard or account URL is an error, not a wrong slug.
_BITBUCKET_RESERVED_PATHS = frozenset(
    {
        "account",
        "dashboard",
        "login",
        "logout",
        "product",
        "repo",
        "signup",
        "site",
        "snippets",
        "socialauth",
        "support",
        "workspace",
        "workspaces",
    }
)


def _normalize_bitbucket_workspace(value: str) -> str:
    """Return the workspace slug, accepting a pasted ``bitbucket.org/<workspace>/...`` URL.

    The first path segment of any bitbucket.org web URL is the workspace (repository and
    settings pages included), so that is what is kept. Anything else must already be a
    single path segment: it is sent to the API as part of the URL path.
    """
    slug = value.strip()
    if not slug:
        return ""
    from_url = _BITBUCKET_WEB_URL.match(slug)
    path = slug[from_url.end() :] if from_url else slug.strip("/")
    slug = re.split(r"[/?#]", path, maxsplit=1)[0] if from_url else path
    if (
        not slug
        or slug in {".", ".."}
        or (from_url and slug.lower() in _BITBUCKET_RESERVED_PATHS)
        or any(ch in _INVALID_WORKSPACE_CHARS or ch.isspace() for ch in slug)
        # Invisible pasted or control characters would be percent-encoded into the path.
        or not _is_header_safe(slug)
    ):
        raise ValueError(
            "Invalid BITBUCKET_WORKSPACE: enter the workspace slug only, e.g. acme "
            "for bitbucket.org/acme."
        )
    return slug


def _is_encoded_basic_credential(token: str) -> bool:
    """Whether ``token`` is an already base64-encoded ``user:secret`` Basic credential."""
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):  # binascii.Error is a ValueError
        return False
    user, sep, secret = decoded.partition(":")
    return bool(sep and user and secret) and _is_header_safe(decoded)


def _validate_api_base(name: str, value: str, *, allow_insecure: bool) -> None:
    """Require an https:// (or opted-in http://) URL with a host and no credentials."""
    # Checked on the raw value, before anything echoes it: a scheme-less ``user:token@host``
    # parses with an empty netloc, so checking only the netloc would miss it.
    if "@" in value:
        raise ValueError(f"Invalid {name}: credentials in the URL are not allowed.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"Invalid {name} {value!r}: contains whitespace or control characters.")
    invalid = ValueError(
        f"Invalid {name} {value!r}: expected an absolute https:// URL with a host, "
        "e.g. https://github.example.com/api/v3."
    )
    try:
        # urlparse, .hostname and .port all raise ValueError on malformed hosts and ports
        # (e.g. an unclosed IPv6 bracket); re-raise with the setting's name.
        parsed = urlparse(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise invalid from None
    scheme = parsed.scheme.lower()
    if scheme == "http" and not allow_insecure:
        raise ValueError(
            f"{name} {value!r} uses http://, which sends the API token in clear text; "
            "use https:// (or set ALLOW_INSECURE_API_BASE=true for local development)."
        )
    if scheme not in {"https", "http"} or not hostname or port == 0:
        raise invalid
    # Checked by character, not parsed component: a bare trailing "?", "#" or ";" parses as
    # empty, yet the clients append endpoint paths to the base, which would land after it.
    if any(ch in value for ch in "?#;"):
        raise ValueError(
            f"Invalid {name} {value!r}: ;params, query strings and fragments are not allowed."
        )
    if not _is_valid_api_host(hostname):
        raise ValueError(
            f"Invalid {name} {value!r}: the host must be a DNS name or an IP address."
        )


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _is_valid_api_host(hostname: str) -> bool:
    """Whether a URL hostname (lowercased by urlparse) is an IP literal or a DNS name.

    urlparse takes everything between ``//`` and the next ``/`` as the host, so without this
    ``https://<b>x</b>`` or a typo such as ``https://api.github.com\\v3`` would pass and fail
    only on the first request. Internationalized names are accepted in their IDNA form.
    """
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    name = hostname[:-1] if hostname.endswith(".") else hostname  # allow one FQDN root dot
    try:
        ascii_name = name.encode("idna").decode("ascii")
    except UnicodeError:  # empty or over-long labels, invalid code points
        return False
    if len(ascii_name) > 253:
        return False
    return all(_DNS_LABEL.fullmatch(label) for label in ascii_name.split("."))


class Settings(BaseSettings):
    """Typed application settings for PipeBoard."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # Validation errors would otherwise repeat the raw input, including token prefixes.
        hide_input_in_errors=True,
    )

    bitbucket_workspace: str = Field(
        default="",
        description=(
            "Bitbucket Cloud workspace slug. A pasted bitbucket.org URL is trimmed to its slug."
        ),
    )
    bitbucket_email: str = Field(
        default="",
        description=(
            "Atlassian account email for an Atlassian API Token (basic). Optional when "
            "BITBUCKET_TOKEN is already 'email:api_token'."
        ),
    )
    bitbucket_token: str = Field(
        default="",
        description=(
            "Atlassian API Token (basic; with BITBUCKET_EMAIL, or as 'email:api_token') or "
            "Workspace Access Token (bearer, Premium)."
        ),
    )
    bitbucket_auth_type: Literal["bearer", "basic"] = Field(
        default="bearer",
        description=(
            "Auth scheme: 'basic' (Atlassian API Token) or 'bearer' (Workspace Access Token)."
        ),
    )
    bitbucket_api_base: str = Field(
        default="https://api.bitbucket.org/2.0",
        description="Bitbucket Cloud REST API v2.0 base URL.",
    )

    github_enabled: bool = Field(
        default=False,
        description=(
            "Enable GitHub Actions. Required alongside GITHUB_TOKEN so a token already exported "
            "in the host environment (gh CLI, Codespaces, CI runners) never enables GitHub."
        ),
    )
    github_token: str = Field(
        default="",
        description="GitHub Fine-Grained or Classic Personal Access Token.",
    )
    github_owner: str = Field(
        default="",
        description="Optional GitHub org or user login to scope repository discovery.",
    )
    github_owner_type: Literal["auto", "org", "user"] = Field(
        default="auto",
        description="GitHub owner type: 'auto', 'org', or 'user'.",
    )
    github_api_base: str = Field(
        default="https://api.github.com",
        description="GitHub REST API base URL (override for GitHub Enterprise Server).",
    )
    github_webhook_secret: str = Field(
        default="",
        description="Optional HMAC secret for GitHub webhooks (falls back to WEBHOOK_SECRET).",
    )
    allow_insecure_api_base: bool = Field(
        default=False,
        description="Allow http:// API base URLs (local development only; sends tokens in clear).",
    )

    poll_interval_active: int = Field(
        default=15,
        ge=5,
        description="Seconds between polls for repos with active builds.",
    )
    poll_interval_idle: int = Field(
        default=180,
        ge=15,
        description="Seconds between polls for idle repos and repo discovery.",
    )

    allowed_hosts: str = Field(
        default="localhost,127.0.0.1",
        description=(
            "Comma-separated hostnames PipeBoard answers to (Host header allowlist). "
            "Loopback hosts and the PUBLIC_ORIGIN host are always included."
        ),
    )
    public_origin: str = Field(
        default="",
        description="Public URL browsers use to reach PipeBoard, e.g. https://pipeboard.example.com.",
    )

    dashboard_username: str = Field(default="admin")
    dashboard_password: str = Field(default="")
    webhook_secret: str = Field(default="")
    read_only_mode: bool = Field(default=False)

    dashboard_password_hash: str = Field(
        default="",
        description=(
            "scrypt hash of the dashboard password set in the browser UI "
            "(DASHBOARD_PASSWORD takes priority when both are set)."
        ),
    )
    setup_token: str = Field(
        default="",
        description="Fixed one-time bootstrap token for remote Setup Mode (env only).",
    )

    database_path: str = Field(default="/data/pipeboard.db")
    config_path: str = Field(
        default="",
        description="Path to the UI-managed config.json (defaults to next to DATABASE_PATH).",
    )
    repo_filter_regex: str = Field(default=".*")
    log_level: str = Field(default="INFO")

    @field_validator(
        "bitbucket_workspace",
        "bitbucket_email",
        "bitbucket_token",
        "github_token",
        "github_owner",
        "webhook_secret",
        "github_webhook_secret",
        "dashboard_password_hash",
        "setup_token",
        "config_path",
    )
    @classmethod
    def _strip_whitespace(cls, value: str) -> str:
        return value.strip()

    @field_validator("bitbucket_workspace")
    @classmethod
    def _validate_bitbucket_workspace(cls, value: str) -> str:
        # PB-055: a pasted URL used to pass here and only fail at the first sync.
        return _normalize_bitbucket_workspace(value)

    @field_validator("bitbucket_email")
    @classmethod
    def _validate_bitbucket_email(cls, value: str) -> str:
        # Joined to the token as ``email:token``, so a colon would split it in the wrong place.
        # Printable ASCII only, as for tokens (PB-053): invisible pasted characters would
        # otherwise be encoded into the credential and fail as a 401.
        local, _, domain = value.partition("@")
        malformed = not (local and domain) or "@" in domain or ":" in value or " " in value
        if value and (malformed or not _is_header_safe(value)):
            raise ValueError(
                "Invalid BITBUCKET_EMAIL: expected the email address of your Atlassian account."
            )
        return value

    @field_validator("dashboard_password_hash")
    @classmethod
    def _validate_password_hash(cls, value: str) -> str:
        if value:
            # Imported here: app.security imports this module.
            from app.security import parse_password_hash

            parse_password_hash(value)
        return value

    @field_validator(*_BLANK_MEANS_DEFAULT, mode="before")
    @classmethod
    def _blank_means_default(cls, value: object, info: ValidationInfo) -> object:
        # ``VAR=`` in .env (or the environment) means "not set", not an invalid empty value.
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value

    @field_validator("bitbucket_auth_type", "github_owner_type", mode="before")
    @classmethod
    def _normalize_lower(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def _validate_allowed_hosts(cls, value: str) -> str:
        entries = [_normalize_allowed_host(part) for part in value.split(",") if part.strip()]
        return ",".join(dict.fromkeys(entries))

    @field_validator("public_origin")
    @classmethod
    def _validate_public_origin(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned:
            return ""
        parsed = urlparse(cleaned)
        error = (
            f"Invalid PUBLIC_ORIGIN {value!r}: expected http(s)://host[:port] "
            "with no path, query or credentials."
        )
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError(error)
        if "*" in parsed.hostname:
            # A wildcard would widen the Host allowlist (``https://*`` disables it entirely);
            # wildcards belong in ALLOWED_HOSTS, PUBLIC_ORIGIN names one concrete origin.
            raise ValueError(
                f"Invalid PUBLIC_ORIGIN {value!r}: wildcards are not allowed; "
                "use ALLOWED_HOSTS for wildcard hosts."
            )
        if parsed.path or parsed.params or parsed.query or parsed.fragment:
            raise ValueError(error)
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(error)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError(error) from exc
        scheme = parsed.scheme.lower()
        host = _host_for_allowlist(parsed.hostname.lower())
        default_port = 443 if scheme == "https" else 80
        netloc = host if port in (None, default_port) else f"{host}:{port}"
        return f"{scheme}://{netloc}"

    @field_validator("repo_filter_regex")
    @classmethod
    def _validate_regex(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"Invalid REPO_FILTER_REGEX: {exc}") from exc
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        # Normalized to one spelling so config.json and the Settings form agree. Not
        # getattr(logging, ...): that also resolves non-levels such as BASIC_FORMAT.
        level = _LOG_LEVEL_ALIASES.get(value.strip().upper())
        if level is None:
            raise ValueError(
                f"Invalid LOG_LEVEL {value.strip()!r}: expected one of {', '.join(LOG_LEVELS)}."
            )
        return level

    @field_validator("bitbucket_api_base", "github_api_base")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @model_validator(mode="after")
    def _validate_api_bases(self) -> Settings:
        allow_insecure = self.allow_insecure_api_base
        _validate_api_base(
            "BITBUCKET_API_BASE", self.bitbucket_api_base, allow_insecure=allow_insecure
        )
        _validate_api_base("GITHUB_API_BASE", self.github_api_base, allow_insecure=allow_insecure)
        return self

    @model_validator(mode="after")
    def _validate_token_characters(self) -> Settings:
        # PB-053: httpx sends header values as ASCII, so such a token would crash building
        # the provider (a 500 on save, a traceback at boot) instead of failing validation.
        # Invisible characters usually come from copy and paste. Never echo the token.
        hint = (
            "contains invalid characters. Tokens must contain only printable ASCII "
            "characters (no invisible or smart-paste characters); re-copy it as plain text."
        )
        if self.github_enabled and not _is_header_safe(self.github_token):
            raise ValueError(f"GITHUB_TOKEN {hint}")
        # Only a Basic ``user:secret`` token may hold non-ASCII characters (an accented
        # username): it is base64-encoded as UTF-8 first. Every other token is a raw token,
        # either sent as is (Bearer, pre-encoded Basic) or an Atlassian API token joined to
        # BITBUCKET_EMAIL, where an invisible pasted character would fail as a 401.
        user_secret_pair = (
            self.bitbucket_auth_type == "basic"
            and not self.bitbucket_email
            and ":" in self.bitbucket_token
        )
        if not user_secret_pair and not _is_header_safe(self.bitbucket_token):
            raise ValueError(f"BITBUCKET_TOKEN {hint}")
        return self

    @model_validator(mode="after")
    def _validate_bitbucket_basic_credential(self) -> Settings:
        # Basic auth needs ``email:api_token``. A bare API token used to be sent as if it
        # were already base64-encoded, which only showed up as a 401 from Bitbucket.
        if self.bitbucket_auth_type == "bearer":
            # Bearer is the code default, so an Atlassian API token configured in the
            # environment without BITBUCKET_AUTH_TYPE would otherwise be sent as Bearer.
            if self.bitbucket_email:
                raise ValueError(
                    "BITBUCKET_EMAIL is only used with BITBUCKET_AUTH_TYPE=basic: set that "
                    "for an Atlassian API token, or leave BITBUCKET_EMAIL empty for a "
                    "workspace access token."
                )
            return self
        if not self.bitbucket_token:
            return self
        if self.bitbucket_email:
            if ":" in self.bitbucket_token or _is_encoded_basic_credential(self.bitbucket_token):
                raise ValueError(
                    "BITBUCKET_TOKEN already includes an email ('email:api_token', or that "
                    "pair Base64-encoded): enter only the API token, or leave "
                    "BITBUCKET_EMAIL empty."
                )
            return self
        if ":" in self.bitbucket_token or _is_encoded_basic_credential(self.bitbucket_token):
            return self
        raise ValueError(
            "An Atlassian API token also needs your Atlassian account email: set "
            "BITBUCKET_EMAIL (or BITBUCKET_TOKEN as 'email:api_token'). For a workspace "
            "access token, use BITBUCKET_AUTH_TYPE=bearer."
        )

    @model_validator(mode="after")
    def _validate_providers(self, info: ValidationInfo) -> Settings:
        # Setup Mode only tolerates *zero* providers; partial or contradictory provider
        # settings still fail fast so a typo in the environment never looks like a fresh install.
        allow_unconfigured = bool((info.context or {}).get("allow_unconfigured"))
        if bool(self.bitbucket_workspace) != bool(self.bitbucket_token):
            raise ValueError(
                "Both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN must be set "
                "to enable Bitbucket Cloud."
            )
        if self.github_enabled and not self.github_token:
            raise ValueError("GITHUB_ENABLED=true requires GITHUB_TOKEN to be set.")
        if not self.bitbucket_enabled and not self.github_enabled:
            if self.github_token:
                raise ValueError(
                    "GITHUB_TOKEN is set but GitHub Actions is not enabled: set "
                    "GITHUB_ENABLED=true to use GitHub (or configure "
                    "BITBUCKET_WORKSPACE + BITBUCKET_TOKEN)."
                )
            if allow_unconfigured:
                return self
            raise ValueError(
                "At least one CI provider must be configured: set "
                "BITBUCKET_WORKSPACE + BITBUCKET_TOKEN and/or "
                "GITHUB_ENABLED=true + GITHUB_TOKEN."
            )
        return self

    @cached_property
    def compiled_repo_filter(self) -> re.Pattern[str]:
        """Compiled regular expression for filtering repository slugs."""
        return re.compile(self.repo_filter_regex)

    @property
    def bitbucket_enabled(self) -> bool:
        """Whether Bitbucket Cloud Pipelines integration is configured."""
        return bool(self.bitbucket_workspace and self.bitbucket_token)

    @property
    def enabled_providers(self) -> list[ProviderType]:
        """Ordered list of enabled CI/CD providers."""
        providers: list[ProviderType] = []
        if self.bitbucket_enabled:
            providers.append(ProviderType.BITBUCKET)
        if self.github_enabled:
            providers.append(ProviderType.GITHUB)
        return providers

    @property
    def effective_github_webhook_secret(self) -> str:
        """Return GITHUB_WEBHOOK_SECRET if configured, else fall back to WEBHOOK_SECRET."""
        return self.github_webhook_secret or self.webhook_secret

    @cached_property
    def parsed_allowed_hosts(self) -> list[str]:
        """Host allowlist for TrustedHostMiddleware, including loopback and PUBLIC_ORIGIN."""
        hosts = [h for h in self.allowed_hosts.split(",") if h]
        if "*" in hosts:
            return ["*"]
        hosts.extend(LOOPBACK_HOSTS)
        if self.public_origin:
            hostname = urlparse(self.public_origin).hostname
            if hostname:
                hosts.append(_host_for_allowlist(hostname))
        return list(dict.fromkeys(hosts))

    @property
    def is_configured(self) -> bool:
        """Whether at least one CI provider is configured (False means Setup Mode)."""
        return bool(self.enabled_providers)

    @property
    def is_loopback_only(self) -> bool:
        """Whether PipeBoard only answers to loopback hosts and has no PUBLIC_ORIGIN.

        Only then can Setup Mode skip the bootstrap token: TrustedHostMiddleware keeps any
        non-loopback Host (LAN IP, DNS-rebinding domain) from reaching the setup routes.
        """
        if self.public_origin:
            return False
        return all(host in LOOPBACK_HOSTS for host in self.parsed_allowed_hosts)

    @property
    def auth_enabled(self) -> bool:
        """Whether HTTP Basic Auth is enabled for dashboard routes."""
        return bool(self.dashboard_password or self.dashboard_password_hash)

    def is_repo_in_scope(
        self,
        provider: ProviderType,
        slug: str,
        *,
        owner: str = "",
        full_name: str = "",
    ) -> bool:
        """Return whether a repository matches the configured provider and repository scope."""
        if provider not in self.enabled_providers:
            return False
        effective_owner = owner.strip()
        if not effective_owner and "/" in full_name:
            effective_owner = full_name.split("/", 1)[0].strip()
        if provider == ProviderType.GITHUB:
            if self.github_owner and effective_owner.lower() != self.github_owner.lower():
                return False
            return bool(
                self.compiled_repo_filter.search(slug)
                or (full_name and self.compiled_repo_filter.search(full_name))
            )
        return bool(
            effective_owner
            and effective_owner.lower() == self.bitbucket_workspace.lower()
            and self.compiled_repo_filter.search(slug)
        )

    def bitbucket_auth_header(self) -> str:
        """Return the formatted Authorization header for Bitbucket Cloud API requests."""
        if self.bitbucket_auth_type == "bearer":
            return f"Bearer {self.bitbucket_token}"
        if self.bitbucket_email:
            credential = f"{self.bitbucket_email}:{self.bitbucket_token}"
        elif ":" in self.bitbucket_token:
            credential = self.bitbucket_token
        else:
            return f"Basic {self.bitbucket_token}"  # already base64-encoded
        encoded = base64.b64encode(credential.encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"


class _MergedSettings(Settings):
    """Settings validated from an explicit, already-merged mapping.

    ``BaseSettings.__init__`` re-reads the process environment and ``.env`` and validates
    without a validation context. Restoring ``BaseModel.__init__`` makes ``model_validate``
    take exactly the given values and honor ``context`` (e.g. ``allow_unconfigured``).
    """

    __init__ = BaseModel.__init__  # type: ignore[assignment]


def validate_merged_settings(
    values: Mapping[str, Any], *, allow_unconfigured: bool = False
) -> Settings:
    """Validate merged config values without reading the environment or ``.env`` again.

    With ``allow_unconfigured=True`` zero configured providers is accepted (Setup Mode);
    partial or invalid provider settings are still rejected.
    """
    return _MergedSettings.model_validate(
        dict(values), context={"allow_unconfigured": allow_unconfigured}
    )
