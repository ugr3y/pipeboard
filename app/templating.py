"""Jinja2 template environment configuration and formatting filters."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi.templating import Jinja2Templates

from app.models import PipelineStatus, ProviderType

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def has_compiled_css() -> bool:
    """Return True if a standalone compiled Tailwind stylesheet exists."""
    return (STATIC_DIR / "app.css").is_file()


def has_vendored_htmx() -> bool:
    """Return True if htmx.min.js is vendored locally."""
    return (STATIC_DIR / "vendor" / "htmx.min.js").is_file()


def relative_time(iso_str: str | None) -> str:
    """Format an ISO 8601 timestamp as a compact human-readable relative string."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    except ValueError:
        return iso_str

    delta = max(0, int((datetime.now(UTC) - dt).total_seconds()))
    if delta < 45:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    days = delta // 86400
    if days < 30:
        return f"{days}d ago"
    return dt.strftime("%Y-%m-%d")


def format_duration(seconds: int | None) -> str:
    """Format build duration in seconds into a concise string like 2m 15s."""
    if seconds is None:
        return "—"
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    minutes, rem_s = divmod(secs, 60)
    if minutes < 60:
        return f"{minutes}m {rem_s:02d}s"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours}h {rem_m:02d}m"


def status_label(status: PipelineStatus | str | None) -> str:
    """Return a clean human-readable display label for a pipeline status."""
    if not status:
        return "No runs"
    val = str(status.value if isinstance(status, PipelineStatus) else status).upper()
    mapping = {
        "SUCCESSFUL": "Successful",
        "FAILED": "Failed",
        "ERROR": "Error",
        "IN_PROGRESS": "Running",
        "PENDING": "Pending",
        "PAUSED": "Paused",
        "STOPPED": "Stopped",
        "EXPIRED": "Expired",
    }
    return mapping.get(val, val.title())


def status_badge_classes(status: PipelineStatus | str | None) -> str:
    """Return semantic CSS classes for pipeline status badges."""
    val = str(status.value if isinstance(status, PipelineStatus) else (status or "")).upper()
    mapping = {
        "SUCCESSFUL": "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30",
        "FAILED": "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30",
        "ERROR": "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30",
        "IN_PROGRESS": "bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-500/30",
        "PENDING": "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30",
        "PAUSED": "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30",
        "STOPPED": "bg-zinc-500/20 text-zinc-300 ring-1 ring-inset ring-zinc-500/30",
        "EXPIRED": "bg-zinc-500/20 text-zinc-400 ring-1 ring-inset ring-zinc-500/30",
    }
    return mapping.get(val, "bg-slate-700/50 text-slate-300 ring-1 ring-inset ring-slate-600/50")


def urlencode_path(value: str) -> str:
    """Percent-encode a path segment (including Bitbucket curly-brace UUIDs)."""
    return quote(str(value), safe="")


def urlencode_repo_key(value: str) -> str:
    """Percent-encode a repository key for ``{repo_key:path}`` routes, preserving ``/``.

    Leaves ``/`` unencoded (e.g. ``github%3Aowner/repo``) so reverse proxies such as
    Apache's default ``AllowEncodedSlashes Off`` do not reject GitHub action URLs.
    """
    return quote(str(value), safe="/")


_SAFE_URL_SCHEMES = frozenset({"http", "https"})


def safe_url(value: str | None) -> str:
    """Return ``value`` only if it is an absolute http(s) URL, else ``""``.

    Upstream/cached URLs are rendered into ``href`` attributes; autoescaping prevents
    attribute breakout but not ``javascript:``/``data:`` schemes, so suppress those.
    """
    if not value:
        return ""
    text = str(value).strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() in _SAFE_URL_SCHEMES and parts.netloc:
        return text
    return ""


_PROVIDER_LABELS = {
    ProviderType.BITBUCKET.value: "Bitbucket",
    ProviderType.GITHUB.value: "GitHub",
}


def provider_label(provider: ProviderType | str | None) -> str:
    """Return a short human-readable provider name (e.g. ``GitHub``)."""
    val = str(provider.value if isinstance(provider, ProviderType) else (provider or ""))
    return _PROVIDER_LABELS.get(val.lower(), val.title() or "Unknown")


def format_timestamp(iso_str: str | None) -> str:
    """Format an ISO 8601 timestamp as a compact absolute UTC time (``HH:MM:SS UTC``)."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return iso_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt = dt.astimezone(UTC)
    if dt.date() == datetime.now(UTC).date():
        return dt.strftime("%H:%M:%S UTC")
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def create_templates() -> Jinja2Templates:
    """Create and configure the Jinja2Templates engine."""
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["relative_time"] = relative_time
    templates.env.filters["format_duration"] = format_duration
    templates.env.filters["status_label"] = status_label
    templates.env.filters["status_badge_classes"] = status_badge_classes
    templates.env.filters["urlencode_path"] = urlencode_path
    templates.env.filters["urlencode_repo_key"] = urlencode_repo_key
    templates.env.filters["provider_label"] = provider_label
    templates.env.filters["safe_url"] = safe_url
    templates.env.filters["format_timestamp"] = format_timestamp
    templates.env.globals["has_compiled_css"] = has_compiled_css
    templates.env.globals["has_vendored_htmx"] = has_vendored_htmx
    return templates


templates = create_templates()
