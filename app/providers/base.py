"""Base protocol, shared exceptions, and utilities for CI/CD providers."""

from __future__ import annotations

import codecs
import posixpath
import re
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable
from urllib.parse import ParseResult, unquote, urlparse

from app import __version__
from app.models import (
    ParsedPipelinesYaml,
    PipelineRun,
    PipelineStep,
    ProviderCapabilities,
    ProviderType,
    Repository,
    TriggerPipelineRequest,
)

# Sent with every provider API request; follows the package version (PB-054).
USER_AGENT = f"PipeBoard/{__version__}"

ANSI_ESCAPE_RE = re.compile(
    r"\x1B(?:"
    r"\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC sequences (hyperlinks, window titles)
    r"|\[[0-?]*[ -/]*[@-~]"  # CSI sequences (SGR colors, cursor control)
    r"|[@-Z\\-_]"  # 2-byte Fe sequences
    r")"
)
_INCOMPLETE_ANSI_TAIL_RE = re.compile(
    r"\x1B(?:"
    r"\][^\x07\x1B]*\x1B?"  # incomplete OSC (optionally ending with first byte of ST)
    r"|\[[0-?]*[ -/]*"  # incomplete CSI
    r")?$"
)
_MAX_PENDING_ESCAPE_CHARS = 1024


def strip_ansi(text: str) -> str:
    """Remove leading UTF-8 BOM and ANSI/OSC escape sequences from terminal log output."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return ANSI_ESCAPE_RE.sub("", text)


def _decode_utf8_tail(encoded: bytes, budget: int) -> str:
    """Decode up to `budget` trailing UTF-8 bytes without splitting multi-byte characters."""
    if budget <= 0 or not encoded:
        return ""
    tail_bytes = encoded[-budget:] if len(encoded) > budget else encoded
    # Skip any orphaned UTF-8 continuation bytes (0b10xxxxxx) at the cut boundary.
    start = 0
    while start < len(tail_bytes) and (tail_bytes[start] & 0xC0) == 0x80:
        start += 1
    return tail_bytes[start:].decode("utf-8", errors="ignore")


def _format_log_truncation_header(max_bytes: int) -> str:
    size_label = f"{max_bytes} B" if max_bytes < 1024 else f"{max_bytes // 1024} KB"
    return f"... [log truncated to last {size_label}] ...\n"


def truncate_log_tail(text: str, max_bytes: int, *, truncated: bool = False) -> str:
    """Return `text` capped to at most `max_bytes` UTF-8 bytes, including any truncation header."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if not truncated and len(encoded) <= max_bytes:
        return text

    header = _format_log_truncation_header(max_bytes)
    header_len = len(header.encode("utf-8"))
    if header_len >= max_bytes:
        return _decode_utf8_tail(encoded, max_bytes)

    tail = _decode_utf8_tail(encoded, max_bytes - header_len)
    return f"{header}{tail}"


class RollingTailBuffer:
    """Memory-bounded rolling byte buffer retaining at most the trailing `limit_bytes`."""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = max(0, limit_bytes)
        self._chunks: deque[bytes] = deque()
        self._size = 0
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self.limit_bytes == 0:
            self.truncated = True
            return
        if len(chunk) >= self.limit_bytes:
            if self._size > 0 or len(chunk) > self.limit_bytes:
                self.truncated = True
            self._chunks.clear()
            self._chunks.append(chunk[-self.limit_bytes :])
            self._size = self.limit_bytes
            return

        self._chunks.append(chunk)
        self._size += len(chunk)
        while self._size > self.limit_bytes:
            self.truncated = True
            excess = self._size - self.limit_bytes
            oldest = self._chunks[0]
            if len(oldest) <= excess:
                self._chunks.popleft()
                self._size -= len(oldest)
            else:
                self._chunks[0] = oldest[excess:]
                self._size -= excess

    def to_bytes(self) -> bytes:
        return b"".join(self._chunks)

    def decode_utf8(self) -> str:
        raw = self.to_bytes()
        if self.truncated and raw:
            start = 0
            while start < len(raw) and (raw[start] & 0xC0) == 0x80:
                start += 1
            raw = raw[start:]
        return raw.decode("utf-8", errors="replace")


class StreamingLogTailBuffer:
    """Incrementally decode UTF-8, strip BOM/ANSI/OSC escapes, and retain the visible tail."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, max_bytes)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._tail = RollingTailBuffer(self.max_bytes)
        self._pending_esc = ""
        self._bom_checked = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        text = self._decoder.decode(chunk, final=False)
        if not text:
            return
        self._process_text(text)

    def _process_text(self, text: str) -> None:
        if not self._bom_checked:
            self._bom_checked = True
            if text.startswith("\ufeff"):
                text = text[1:]
                if not text:
                    return

        combined = self._pending_esc + text
        match = _INCOMPLETE_ANSI_TAIL_RE.search(combined)
        if match and (len(combined) - match.start()) <= _MAX_PENDING_ESCAPE_CHARS:
            self._pending_esc = combined[match.start() :]
            head = combined[: match.start()]
        else:
            self._pending_esc = ""
            head = combined

        visible = ANSI_ESCAPE_RE.sub("", head)
        if visible:
            self._tail.append(visible.encode("utf-8"))

    def finish(self) -> str:
        trailing = self._decoder.decode(b"", final=True)
        if trailing:
            self._process_text(trailing)
        if self._pending_esc:
            leftover = ANSI_ESCAPE_RE.sub("", self._pending_esc)
            self._pending_esc = ""
            if leftover:
                self._tail.append(leftover.encode("utf-8"))
        return truncate_log_tail(
            self._tail.decode_utf8(),
            self.max_bytes,
            truncated=self._tail.truncated,
        )


def normalized_url_origin(url_or_parsed: str | ParseResult) -> tuple[str, str, int | None]:
    """Return normalized `(scheme, hostname, effective_port)` for origin comparisons."""
    parsed = urlparse(url_or_parsed) if isinstance(url_or_parsed, str) else url_or_parsed
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return scheme, host, port


def validate_same_api_url(url: str, base_url: str, *, context: str = "pagination URL") -> str:
    """Ensure `url` matches `base_url`'s normalized origin and base path prefix."""
    parsed = urlparse(url)
    base_parsed = urlparse(base_url)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Refusing to follow {context} containing credentials.")
    try:
        url_origin = normalized_url_origin(parsed)
        base_origin = normalized_url_origin(base_parsed)
    except ValueError as exc:
        raise ValueError(f"Refusing to follow {context} with invalid port.") from exc

    if not url_origin[0] or not url_origin[1] or url_origin != base_origin:
        raise ValueError(
            f"Refusing to follow {context} to unexpected host/origin: "
            f"{parsed.scheme}://{parsed.netloc}"
        )

    base_path = base_parsed.path.rstrip("/")
    if base_path:
        raw_path = parsed.path or "/"
        decoded_path = unquote(raw_path)
        if "\\" in raw_path or "\\" in decoded_path:
            raise ValueError(
                f"Refusing to follow {context} with invalid path separator: {parsed.path}"
            )
        for candidate in (raw_path, decoded_path):
            norm_path = posixpath.normpath(candidate)
            if norm_path != base_path and not norm_path.startswith(f"{base_path}/"):
                raise ValueError(
                    f"Refusing to follow {context} outside API base path '{base_path}': "
                    f"{parsed.path}"
                )
    return url


class ProviderAPIError(Exception):
    """Base error raised when an upstream CI/CD provider API returns an unexpected response."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after: float | None = None,
        provider: ProviderType | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        # Non-error upstream statuses (e.g. malformed 200 JSON or unexpected 3xx redirect)
        # must map to 502 Bad Gateway rather than propagating 200/3xx to API clients.
        if status_code is not None and status_code < 400:
            status_code = 502
        self.status_code = status_code
        self.retry_after = retry_after
        self.provider = provider


class ProviderRateLimitError(ProviderAPIError):
    """Raised when an upstream provider enforces API rate limits after retries are exhausted."""


class ProviderNotFoundError(ProviderAPIError):
    """Raised when a requested upstream provider resource returns HTTP 404."""


@runtime_checkable
class CIProvider(Protocol):
    """Unified async interface implemented by every PipeBoard CI/CD provider."""

    provider_type: ProviderType
    display_name: str
    capabilities: ProviderCapabilities
    on_rate_limit: Callable[[float], Awaitable[None]] | None

    async def aclose(self) -> None:
        """Close underlying network resources."""
        ...

    async def list_repositories(self) -> list[Repository]:
        """Discover all repositories visible to this provider matching the configured filter."""
        ...

    async def probe_has_pipelines(self, repo: Repository) -> bool:
        """Return True if the repository has CI pipelines/workflows configured."""
        ...

    async def list_pipelines(self, repo: Repository, limit: int = 10) -> list[PipelineRun]:
        """Fetch the most recent pipeline/workflow runs for a repository."""
        ...

    async def list_branches(self, repo: Repository) -> list[str]:
        """List branch names available for triggering pipelines on a repository."""
        ...

    async def get_trigger_metadata(
        self,
        repo: Repository,
        branch: str,
    ) -> tuple[ParsedPipelinesYaml, str | None]:
        """Load triggerable pipelines/workflows and their input variables for a branch."""
        ...

    async def trigger_pipeline(
        self,
        repo: Repository,
        request: TriggerPipelineRequest,
    ) -> PipelineRun | None:
        """Trigger a pipeline/workflow run.

        Returns the newly created PipelineRun when the provider returns it synchronously
        (e.g., Bitbucket Cloud), or None when dispatch is asynchronous (e.g., GitHub Actions 204).
        """
        ...

    async def rerun_pipeline(
        self,
        repo: Repository,
        target_run: PipelineRun | None,
    ) -> PipelineRun | None:
        """Re-run a previous pipeline execution (or default branch if no prior run exists)."""
        ...

    async def list_steps(self, repo: Repository, pipeline_uuid: str) -> list[PipelineStep]:
        """List steps (or jobs) belonging to a pipeline/workflow run."""
        ...

    async def get_step_log(
        self,
        repo: Repository,
        pipeline_uuid: str,
        step_uuid: str,
        max_bytes: int = 512_000,
    ) -> str:
        """Fetch ANSI-stripped terminal log output for a single step/job."""
        ...
