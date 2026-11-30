"""Setup Wizard (``/setup``) and Settings (``/settings``) routes.

Both pages render one shared form (``partials/config_form.html``) and save through
``PipeBoardRuntime.apply_ui_config``, which validates, persists config.json and live-reloads
providers and the poller. ``/setup`` only exists while PipeBoard is unconfigured (Setup
Mode); ``/settings`` only once it is configured.

HTMX requests get HTML fragments (escaped error lists, connection-test results); other
clients get a redirect on success and JSON errors.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from starlette.datastructures import FormData

from app.config import LOG_LEVELS, Settings, validate_merged_settings
from app.config_store import SECRET_CONFIG_FIELDS, UI_CONFIG_FIELDS, ConfigStoreError
from app.models import ProviderType
from app.runtime import PipeBoardRuntime, SetupAlreadyCompletedError, TokenDestinationError
from app.security import (
    require_configured,
    require_dashboard_auth,
    require_same_origin,
    require_writable,
    setup_token_matches,
)
from app.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(tags=["config"])

# Checkboxes: an unchecked box is absent from the submitted form, which means "false".
_BOOL_FIELDS: tuple[str, ...] = ("github_enabled", "read_only_mode")
_TEXT_FIELDS: tuple[str, ...] = tuple(sorted(UI_CONFIG_FIELDS - set(_BOOL_FIELDS)))
# Optional secrets get a "Clear" checkbox. Provider tokens are removed by disabling the
# provider instead (an enabled provider without a token is invalid anyway).
CLEARABLE_SECRETS: tuple[str, ...] = (
    "dashboard_password",
    "webhook_secret",
    "github_webhook_secret",
)

_PROVIDER_FIELDS: dict[ProviderType, tuple[str, ...]] = {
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
# What a connection test needs before it can probe anything.
_TEST_REQUIRED: dict[ProviderType, tuple[tuple[str, ...], str]] = {
    ProviderType.BITBUCKET: (
        ("bitbucket_workspace", "bitbucket_token"),
        "Enter both the Bitbucket workspace and token to test the connection.",
    ),
    ProviderType.GITHUB: (("github_token",), "Enter the GitHub token to test the connection."),
}
_BITBUCKET_REQUIRED = frozenset({"bitbucket_workspace", "bitbucket_token"})
# Starlette renamed HTTP_422_UNPROCESSABLE_ENTITY; the number works with every version.
_UNPROCESSABLE = 422

FIELD_LABELS: dict[str, str] = {
    "bitbucket_workspace": "Bitbucket workspace",
    "bitbucket_email": "Bitbucket email",
    "bitbucket_token": "Bitbucket token",
    "bitbucket_auth_type": "Bitbucket auth type",
    "bitbucket_api_base": "Bitbucket API base URL",
    "github_enabled": "GitHub Actions",
    "github_token": "GitHub token",
    "github_owner": "GitHub owner",
    "github_owner_type": "GitHub owner type",
    "github_api_base": "GitHub API base URL",
    "github_webhook_secret": "GitHub webhook secret",
    "poll_interval_active": "Active poll interval",
    "poll_interval_idle": "Idle poll interval",
    "dashboard_username": "Dashboard username",
    "dashboard_password": "Dashboard password",
    "dashboard_password_hash": "Dashboard password",
    "webhook_secret": "Webhook secret",
    "read_only_mode": "Read-only mode",
    "repo_filter_regex": "Repository filter",
    "log_level": "Log level",
}


class _FormError(Exception):
    """A request the form should report inline (or as JSON for non-HTMX clients)."""

    def __init__(
        self, status_code: int, *messages: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(messages[0] if messages else "")
        self.status_code = status_code
        self.messages = list(messages)
        self.headers = headers


@dataclass(frozen=True)
class FieldView:
    """What the form shows for one setting (secrets never carry their value)."""

    value: Any
    locked: bool
    saved: bool = False


def _runtime(request: Request) -> PipeBoardRuntime:
    return request.app.state.runtime


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


def _error_response(request: Request, error: _FormError) -> Response:
    if _is_htmx(request):
        return templates.TemplateResponse(
            request=request,
            name="partials/config_form_error.html",
            context={"errors": error.messages},
            status_code=error.status_code,
            headers=error.headers,
        )
    detail: str | list[str] = error.messages[0] if len(error.messages) == 1 else error.messages
    return JSONResponse({"detail": detail}, status_code=error.status_code, headers=error.headers)


def validation_messages(exc: ValidationError) -> list[str]:
    """Readable, de-duplicated messages for a settings ``ValidationError``.

    ``Settings`` hides inputs in its errors, so no submitted secret is echoed.
    """
    messages: list[str] = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        message = str(error.get("msg") or "Invalid value.").removeprefix("Value error, ")
        loc = error.get("loc") or ()
        field = str(loc[0]) if loc else ""
        label = FIELD_LABELS.get(field)
        # Most validator messages already name the setting (e.g. "Invalid LOG_LEVEL ...").
        if label and field.upper() not in message:
            message = f"{label}: {message}"
        if message not in messages:
            messages.append(message)
    return messages or ["The configuration is invalid."]


# ---------------------------------------------------------------------------
# Form parsing
# ---------------------------------------------------------------------------


def _form_str(form: FormData, name: str) -> str | None:
    value = form.get(name)
    return value if isinstance(value, str) else None  # ignore file uploads


def _checked(form: FormData, name: str) -> bool:
    value = _form_str(form, name)
    return value is not None and value.strip().lower() in {"on", "true", "1", "yes"}


def _bitbucket_on(form: FormData, locked: frozenset[str]) -> bool:
    # An environment value for either credential forces Bitbucket on (one without the
    # other fails validation); the UI shows that toggle checked and disabled.
    return bool(locked & _BITBUCKET_REQUIRED) or _checked(form, "bitbucket_enabled")


def _drops_bitbucket_email(auth_type: object, locked: frozenset[str]) -> bool:
    """Whether the hidden email field must be ignored: Bearer auth never uses it, and
    ``Settings`` rejects an email with Bearer (for env configs that forgot basic)."""
    if "bitbucket_email" in locked:
        return False  # an env email with Bearer is a real misconfiguration; report it
    return (str(auth_type or "").strip().lower() or "bearer") == "bearer"


def _github_on(form: FormData, runtime: PipeBoardRuntime) -> bool:
    if "github_enabled" in runtime.env_locked_fields:
        return runtime.settings.github_enabled
    return _checked(form, "github_enabled")


def _parse_config_form(
    form: FormData, runtime: PipeBoardRuntime
) -> tuple[dict[str, Any], set[str]]:
    """Translate a submitted form into ``apply_ui_config(updates, clear=...)`` arguments."""
    updates: dict[str, Any] = {}
    for name in _TEXT_FIELDS:
        value = _form_str(form, name)
        if value is not None:
            updates[name] = value
    for name in _BOOL_FIELDS:
        updates[name] = "true" if _checked(form, name) else "false"
    clear = {name for name in CLEARABLE_SECRETS if _checked(form, f"{name}_clear")}

    locked = runtime.env_locked_fields
    if not _bitbucket_on(form, locked):
        for name in _PROVIDER_FIELDS[ProviderType.BITBUCKET]:
            updates.pop(name, None)
        clear |= _BITBUCKET_REQUIRED | {"bitbucket_email"}
    else:
        auth_type = (
            runtime.settings.bitbucket_auth_type
            if "bitbucket_auth_type" in locked or "bitbucket_auth_type" not in updates
            else updates["bitbucket_auth_type"]
        )
        if _drops_bitbucket_email(auth_type, locked):
            updates.pop("bitbucket_email", None)
            clear.add("bitbucket_email")
    github_on = _github_on(form, runtime)
    updates["github_enabled"] = "true" if github_on else "false"
    if not github_on:
        for name in _PROVIDER_FIELDS[ProviderType.GITHUB]:
            updates.pop(name, None)
        clear.add("github_token")  # don't keep a credential for a disabled provider
    return updates, clear


async def _save(
    runtime: PipeBoardRuntime,
    updates: dict[str, Any],
    clear: set[str],
    *,
    from_setup: bool,
) -> Settings:
    try:
        return await runtime.apply_ui_config(updates, from_setup=from_setup, clear=clear)
    except TokenDestinationError as exc:
        raise _FormError(_UNPROCESSABLE, str(exc)) from exc
    except ValidationError as exc:
        raise _FormError(_UNPROCESSABLE, *validation_messages(exc)) from exc
    except SetupAlreadyCompletedError as exc:
        raise _FormError(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ConfigStoreError as exc:
        logger.error("Could not save configuration: %s", exc)
        raise _FormError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"Could not save the configuration: {exc}",
        ) from exc


async def _connection_test(
    request: Request,
    runtime: PipeBoardRuntime,
    form: FormData,
    provider_name: str,
    *,
    from_setup: bool,
) -> Response:
    try:
        provider = ProviderType(provider_name.strip().lower())
    except ValueError:
        raise _FormError(_UNPROCESSABLE, "Unknown provider to test.") from None
    fields = _PROVIDER_FIELDS[provider]
    updates = {name: value for name in fields if (value := _form_str(form, name)) is not None}
    # Setup tests only what was typed (plus env): never values someone else just saved.
    merged = await runtime.preview_ui_config(updates, use_saved=not from_setup)
    required, missing_message = _TEST_REQUIRED[provider]
    if not all(str(merged.get(name) or "").strip() for name in required):
        raise _FormError(_UNPROCESSABLE, missing_message)
    try:
        runtime.check_token_destinations(updates, merged, providers=(provider,))
    except TokenDestinationError as exc:
        raise _FormError(_UNPROCESSABLE, str(exc)) from exc

    # Validate only what the probe uses, so an unrelated invalid field (e.g. the other
    # provider, half filled in) does not block testing this one.
    values = {name: merged[name] for name in (*fields, "allow_insecure_api_base") if name in merged}
    if provider == ProviderType.GITHUB:
        values["github_enabled"] = True
    elif _drops_bitbucket_email(values.get("bitbucket_auth_type"), runtime.env_locked_fields):
        values.pop("bitbucket_email", None)  # hidden for Bearer; a save clears it too
    try:
        candidate = validate_merged_settings(values, allow_unconfigured=True)
    except ValidationError as exc:
        raise _FormError(_UNPROCESSABLE, *validation_messages(exc)) from exc

    result = await runtime.test_connection(provider, candidate)
    if _is_htmx(request):
        return templates.TemplateResponse(
            request=request,
            name="partials/config_test_result.html",
            context={"result": result},
        )
    return JSONResponse(
        {
            "ok": result.ok,
            "provider": result.provider.value,
            "message": result.message,
            "details": result.details,
        }
    )


# ---------------------------------------------------------------------------
# Template context
# ---------------------------------------------------------------------------


def _field_views(runtime: PipeBoardRuntime) -> dict[str, FieldView]:
    settings = runtime.settings
    locked = runtime.env_locked_fields
    views: dict[str, FieldView] = {}
    for name in UI_CONFIG_FIELDS:
        if name == "dashboard_password":
            views[name] = FieldView("", name in locked, saved=settings.auth_enabled)
        elif name in SECRET_CONFIG_FIELDS:
            views[name] = FieldView("", name in locked, saved=bool(getattr(settings, name)))
        else:
            views[name] = FieldView(getattr(settings, name), name in locked)
    # Most Bitbucket users have an Atlassian API token (Basic); Bearer needs Premium. Offer
    # Basic whenever Bitbucket is being added (in Setup or later in Settings) unless an
    # auth type was chosen before.
    if (
        not settings.bitbucket_enabled
        and "bitbucket_auth_type" not in locked
        and "bitbucket_auth_type" not in runtime.stored_config
    ):
        views["bitbucket_auth_type"] = FieldView("basic", False)
    return views


def _form_context(runtime: PipeBoardRuntime, *, mode: str, notice: str = "") -> dict[str, Any]:
    settings = runtime.settings
    locked = runtime.env_locked_fields
    setup = mode == "setup"
    return {
        "mode": mode,
        "submit_url": "/api/setup" if setup else "/api/settings",
        "test_url": "/api/setup/test" if setup else "/api/settings/test",
        "fields": _field_views(runtime),
        "requires_setup_token": setup and runtime.requires_setup_token,
        "setup_token_from_env": bool(settings.setup_token),
        "read_only": not setup and settings.read_only_mode,
        "bitbucket_on": settings.bitbucket_enabled or bool(locked & _BITBUCKET_REQUIRED),
        "bitbucket_toggle_locked": bool(locked & _BITBUCKET_REQUIRED),
        "github_on": settings.github_enabled,
        "github_toggle_locked": "github_enabled" in locked,
        "open_network": not settings.is_loopback_only,
        "auth_enabled": settings.auth_enabled,
        "any_locked": bool(locked & UI_CONFIG_FIELDS),
        "log_levels": LOG_LEVELS,
        "notice": notice,
    }


def _settings_page_context(runtime: PipeBoardRuntime) -> dict[str, Any]:
    settings = runtime.settings
    store = runtime.config_store
    return {
        **_form_context(runtime, mode="settings"),
        "runtime_environment": [
            ("DATABASE_PATH", settings.database_path),
            (
                "CONFIG_PATH",
                str(store.path) if store.path is not None else "Not saved (in-memory database)",
            ),
            ("ALLOWED_HOSTS", ", ".join(settings.parsed_allowed_hosts)),
            ("PUBLIC_ORIGIN", settings.public_origin or "Not set"),
        ],
    }


# ---------------------------------------------------------------------------
# Setup Mode
# ---------------------------------------------------------------------------


async def _require_setup_mode(request: Request) -> None:
    """``/api/setup*`` only exists until setup completes."""
    if _runtime(request).is_configured:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Setup is already complete; use /settings to change the configuration.",
        )


def _check_still_in_setup_mode(runtime: PipeBoardRuntime, *, conflict: bool) -> None:
    """Re-check Setup Mode after the request body was read.

    ``_require_setup_mode`` runs before the (possibly slow) body arrives. If setup finished
    meanwhile, the setup token is already cleared and config.json holds someone else's
    credentials, so the request must stop here: ``409`` for a save, ``404`` otherwise.
    """
    if not runtime.is_configured:
        return
    if conflict:
        raise _FormError(status.HTTP_409_CONFLICT, str(SetupAlreadyCompletedError()))
    raise _FormError(
        status.HTTP_404_NOT_FOUND,
        "Setup is already complete; use /settings to change the configuration.",
    )


def _check_setup_token(request: Request, runtime: PipeBoardRuntime, form: FormData) -> None:
    """Enforce the bootstrap token (with brute-force throttling) when Setup Mode needs one."""
    expected = runtime.setup_token
    if expected is None:
        return
    throttle = runtime.setup_throttle
    client = throttle.client_key(request)
    wait = throttle.retry_after(client)
    if wait:
        raise _FormError(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Too many failed setup token attempts; try again in {wait} seconds.",
            headers={"Retry-After": str(wait)},
        )
    provided = (_form_str(form, "setup_token") or "").strip()
    if not provided:
        raise _FormError(
            status.HTTP_401_UNAUTHORIZED,
            "Enter the setup token: it is printed in the PipeBoard container logs "
            "(or use the SETUP_TOKEN you configured).",
        )
    if not setup_token_matches(provided, expected):
        throttle.record_failure(client)
        logger.warning("Rejected a setup request with an invalid setup token from %s.", client)
        raise _FormError(status.HTTP_403_FORBIDDEN, "The setup token is not valid.")


@router.get(
    "/setup",
    response_class=HTMLResponse,
    dependencies=[Depends(require_dashboard_auth)],
)
async def setup_page(request: Request) -> Response:
    """First-run Setup Wizard (redirects to the dashboard once configured)."""
    runtime = _runtime(request)
    if runtime.is_configured:
        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request=request,
        name="setup.html",
        context=_form_context(runtime, mode="setup"),
    )


@router.post(
    "/api/setup/test",
    dependencies=[
        Depends(require_dashboard_auth),
        Depends(_require_setup_mode),
        Depends(require_same_origin),
    ],
)
async def setup_test_connection(request: Request, provider: str = Query(default="")) -> Response:
    """Read-only provider connection test for the values typed into the Setup Wizard."""
    runtime = _runtime(request)
    form = await request.form()
    try:
        _check_still_in_setup_mode(runtime, conflict=False)
        _check_setup_token(request, runtime, form)
        return await _connection_test(request, runtime, form, provider, from_setup=True)
    except _FormError as error:
        return _error_response(request, error)


@router.post(
    "/api/setup",
    dependencies=[
        Depends(require_dashboard_auth),
        Depends(_require_setup_mode),
        Depends(require_same_origin),
    ],
)
async def submit_setup(request: Request) -> Response:
    """Save the first configuration and switch to Running Mode without a restart."""
    runtime = _runtime(request)
    form = await request.form()
    try:
        _check_still_in_setup_mode(runtime, conflict=True)
        _check_setup_token(request, runtime, form)
        updates, clear = _parse_config_form(form, runtime)
        await _save(runtime, updates, clear, from_setup=True)
    except _FormError as error:
        return _error_response(request, error)
    if _is_htmx(request):
        return Response(status_code=status.HTTP_200_OK, headers={"HX-Redirect": "/"})
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# Settings (Running Mode)
# ---------------------------------------------------------------------------

_SETTINGS_WRITE_DEPENDENCIES = [
    Depends(require_dashboard_auth),
    Depends(require_configured),
    Depends(require_same_origin),
    Depends(require_writable),
]


@router.get(
    "/settings",
    response_class=HTMLResponse,
    dependencies=[Depends(require_dashboard_auth)],
)
async def settings_page(request: Request) -> Response:
    """Settings page (viewable in READ_ONLY_MODE; secrets are never rendered)."""
    runtime = _runtime(request)
    if not runtime.is_configured:
        return RedirectResponse("/setup", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context=_settings_page_context(runtime),
    )


@router.post("/api/settings/test", dependencies=_SETTINGS_WRITE_DEPENDENCIES)
async def settings_test_connection(request: Request, provider: str = Query(default="")) -> Response:
    """Read-only connection test; blank secret inputs test the saved secret."""
    runtime = _runtime(request)
    form = await request.form()
    try:
        return await _connection_test(request, runtime, form, provider, from_setup=False)
    except _FormError as error:
        return _error_response(request, error)


@router.post("/api/settings", dependencies=_SETTINGS_WRITE_DEPENDENCIES)
async def submit_settings(request: Request) -> Response:
    """Validate, save and live-apply changed settings."""
    runtime = _runtime(request)
    form = await request.form()
    try:
        updates, clear = _parse_config_form(form, runtime)
        await _save(runtime, updates, clear, from_setup=False)
    except _FormError as error:
        return _error_response(request, error)
    if not _is_htmx(request):
        return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
    # Re-render the whole form so saved indicators, toggles and read-only state are current.
    return templates.TemplateResponse(
        request=request,
        name="partials/config_form.html",
        context=_form_context(runtime, mode="settings", notice="Settings saved and applied."),
        headers={
            "HX-Retarget": "#config-form",
            "HX-Reswap": "outerHTML",
            "HX-Trigger": json.dumps(
                {"show-toast": {"message": "Settings saved and applied.", "type": "success"}}
            ),
        },
    )
